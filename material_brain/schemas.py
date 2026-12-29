"""Orthogonal 3-layer schemas and deterministic closure validators for MB (MaterialBrain)."""

from __future__ import annotations

import re

ASSESSMENT_VALUES = (
    "supported",
    "supported_limited",
    "mixed_evidence",
    "refuted",
    "insufficient_evidence",
    "unassessed",
)

ASSESSMENT_LABELS = {
    "supported": "证据充分支持",
    "supported_limited": "有条件/有限支持",
    "mixed_evidence": "正反证据并存",
    "refuted": "与证据相悖",
    "insufficient_evidence": "证据不足",
    "unassessed": "未评价",
}

MATERIAL_TYPES = {
    "paper": "论文",
    "patent": "专利",
    "experiment_record": "实验记录",
    "expert_note": "专家笔记/机理经验",
    "book": "书籍/专著",
    "link": "在线资料/链接",
}

EVIDENCE_BASIS_VALUES = (
    "experimental",
    "mechanistic_prior",
    "literature_review",
)

EVIDENCE_BASIS_LABELS = {
    "experimental": "实测支撑",
    "mechanistic_prior": "机理/经验先验",
    "literature_review": "文献综述归纳",
}

SAMPLE_TYPE_VALUES = (
    "formulation",
    "precursor",
    "characterization_alias",
)

SAMPLE_TYPE_LABELS = {
    "formulation": "配方样品",
    "precursor": "原料/前驱体",
    "characterization_alias": "表征复测别名",
}

INGREDIENT_ROLE_SUGGESTIONS = (
    "基体生胶",
    "基膜",
    "补强填料",
    "功能填料",
    "硫化剂",
    "促进剂",
    "活化剂",
    "偶联剂",
    "防老剂",
    "操作油",
    "粘结剂",
    "溶剂",
    "着色剂",
    "其他助剂",
)

DATA_ORIGIN_VALUES = (
    "table_measured",
    "plot_estimated",
    "model_predicted",
    "derived",
)

DATA_ORIGIN_LABELS = {
    "table_measured": "表格实测",
    "plot_estimated": "图表估读",
    "model_predicted": "模型预测",
    "derived": "推导计算",
}

_INGREDIENT_KEYS = frozenset({"name", "role", "grade", "amount_text", "unit", "is_variable"})
_PROCESS_PARAM_KEYS = frozenset({"stage", "param", "value_text", "unit"})

_PLOT_ESTIMATE_HINTS = (
    "图表读数估算",
    "图表估读",
    "图读数",
    "曲线读数",
    "目测读数",
    "图中估算",
    "plot_estimated",
)

_MODEL_PREDICT_HINTS = (
    "模型预测",
    "模拟预测",
    "理论预测",
    "拟合预测",
    "模型计算",
    "arrhenius",
    "model_predicted",
    "model predicted",
    "predicted",
)

_DERIVED_HINTS = (
    "推导计算",
    "公式计算",
    "间接计算",
    "衍生计算",
)


def infer_data_origin(measurement: dict) -> str:
    """Return explicit data_origin or infer a sensible default for legacy measurements."""
    raw = str(measurement.get("data_origin") or "").strip()
    if raw in DATA_ORIGIN_VALUES:
        return raw
    cond = str(measurement.get("conditions") or "").strip()
    cond_low = cond.lower()
    val = str(measurement.get("value_text") or "").strip()
    if any(tok in cond_low for tok in _MODEL_PREDICT_HINTS):
        return "model_predicted"
    if any(tok in cond_low for tok in _PLOT_ESTIMATE_HINTS) or "≈" in val:
        return "plot_estimated"
    if any(tok in cond_low for tok in _DERIVED_HINTS):
        return "derived"
    return "table_measured"


_EXACT_UNIT_TOKENS = frozenset(
    {
        "%",
        "wt%",
        "wt.%",
        "vol%",
        "vol.%",
        "mol%",
        "at%",
        "phr",
        "ppm",
        "ppb",
        "°",
        "deg",
        "°c",
        "℃",
        "°f",
        "℉",
        "k",
        "s",
        "sec",
        "min",
        "h",
        "hr",
        "hrs",
        "nm",
        "μm",
        "µm",
        "um",
        "mm",
        "cm",
        "m",
        "mil",
        "in",
        "g",
        "mg",
        "kg",
        "lb",
        "lbf",
        "n",
        "kn",
        "gf",
        "kgf",
        "pa",
        "kpa",
        "mpa",
        "gpa",
        "bar",
        "mbar",
        "psi",
        "atm",
        "mu",
        "irhd",
        "shore a",
        "shore d",
        "shore oo",
        "shore 00",
        "n/mm",
        "kn/m",
        "n·m",
        "n*m",
        "dn·m",
        "dn*m",
        "dn/m",
        "lb·in",
        "lbf·in",
        "lb-in",
        "lbf-in",
        "kg·m",
        "kgf·m",
        "kgf·cm",
        "kgf/cm²",
        "kgf/cm2",
        "kgf cm^-2",
        "kgf cm-2",
        "gf/mm²",
        "gf/mm2",
        "gf/mil",
        "s/cm",
        "ms/cm",
        "μs/cm",
        "µs/cm",
        "us/cm",
        "s/m",
        "s cm^-1",
        "s cm-1",
        "ms cm^-1",
        "ms cm-1",
        "s m^-1",
        "s m-1",
        "mah/g",
        "mah g^-1",
        "mah g-1",
        "mah/cm²",
        "mah/cm2",
        "mah cm^-2",
        "mah cm-2",
        "g/cm³",
        "g/cm3",
        "g cm^-3",
        "g cm-3",
        "mg/cm²",
        "mg/cm2",
        "mg cm^-2",
        "mg cm-2",
        "mm³",
        "mm3",
        "cm³",
        "cm3",
        "mol/cm³",
        "mol/cm3",
        "mol cm^-3",
        "mol cm-3",
        "mol/m³",
        "mol/m3",
        "mol/l",
        "s/100ml",
        "s/100 ml",
        "sec/100ml",
        "sec/100 ml",
        "s 100ml^-1",
        "s 100ml-1",
        "j/m",
        "kj/m²",
        "kj/m2",
        "j/g",
        "kj/mol",
        "w/m·k",
        "w/(m·k)",
        "w/m k",
        "m²/g",
        "m2/g",
        "ω",
        "ohm",
        "ω·cm²",
        "ohm·cm²",
        "v",
        "mv",
        "kv",
        "ma",
        "ma/cm²",
        "ma/cm2",
        "hz",
        "khz",
        "mhz",
        "ml",
        "g/mol",
        "kda",
        "db",
        "c",
        "rpm",
    }
)

# Single-letter units that must match exact case so acronyms like (MD), (TD), (A), (C), (L) are not stripped
_CASE_SENSITIVE_SINGLE_UNITS = frozenset({"m", "g", "s", "h", "N", "V", "K", "Ω", "%", "°"})

_UNIT_ATOM_RE = (
    r"(?:100\s*)?"
    r"(?:kPa|MPa|GPa|Pa|kN|dN|mN|kgf|gf|lbf|lb|bar|mbar|psi|atm|"
    r"mAh|Ah|mS|μS|µS|uS|S|mA|kV|mV|V|Hz|kHz|MHz|kJ|J|W|Ω|ohm|"
    r"mol|kDa|Da|mg|kg|g|nm|μm|µm|um|mm|cm|m|mil|in|mL|ml|L|"
    r"min|sec|hrs|hr|s|h|°C|℃|°F|℉|K|°|deg|MU|IRHD|rpm|dB|"
    r"Shore\s+(?:A|D|OO|00)|wt\.?%|vol\.?%|mol%|at%|phr|ppm|ppb|%|N)"
    r"(?:\^?-?[123]|²|³|⁻¹|⁻²|⁻³)?"
)
_COMPOUND_UNIT_RE = re.compile(rf"^{_UNIT_ATOM_RE}(?:(?:\s*[·•*/]\s*|\s+){_UNIT_ATOM_RE})+$")
_TRAILING_UNIT_PAREN_RE = re.compile(r"^(.*?)\s*[（(]([^()（）]+)[)）]\s*$")


def _looks_like_unit(token: str) -> bool:
    cleaned = re.sub(r"\s+", " ", (token or "").strip())
    if not cleaned:
        return False
    # Normalize unicode superscripts for lookup
    norm = (
        cleaned.replace("⁻¹", "^-1")
        .replace("⁻²", "^-2")
        .replace("⁻³", "^-3")
        .replace("²", "^2")
        .replace("³", "^3")
    )
    if len(cleaned) == 1:
        return cleaned in _CASE_SENSITIVE_SINGLE_UNITS
    # Avoid stripping short all-caps direction/method acronyms like MD, TD, MH, ML, EN, CN
    if re.fullmatch(r"[A-Z]{2}", cleaned) and cleaned not in ("MU", "PA"):
        return False
    low = norm.lower()
    if low in _EXACT_UNIT_TOKENS or cleaned.lower() in _EXACT_UNIT_TOKENS:
        return True
    if _COMPOUND_UNIT_RE.match(cleaned):
        return True
    return False


def strip_metric_unit_parens(metric: str) -> tuple[str, str]:
    """Strip a trailing unit parenthetical like '撕裂强度 (N/mm)' -> ('撕裂强度', 'N/mm')."""
    raw = (metric or "").strip()
    if not raw:
        return "", ""
    m = _TRAILING_UNIT_PAREN_RE.match(raw)
    if not m:
        return raw, ""
    base = m.group(1).strip()
    inside = m.group(2).strip()
    if not base or not _looks_like_unit(inside):
        return raw, ""
    return base, inside


def sanitize_three_layer_metrics(doc: object) -> object:
    """Deterministically strip unit parens from measurement metrics and fill missing unit/data_origin."""
    if not isinstance(doc, dict):
        return doc
    measurements = doc.get("measurements")
    if not isinstance(measurements, list):
        return doc
    for meas in measurements:
        if not isinstance(meas, dict):
            continue
        raw_metric = meas.get("metric")
        if isinstance(raw_metric, str) and raw_metric.strip():
            clean_metric, extracted_unit = strip_metric_unit_parens(raw_metric)
            if clean_metric and extracted_unit:
                meas["metric"] = clean_metric
                if not str(meas.get("unit") or "").strip():
                    meas["unit"] = extracted_unit
        if not str(meas.get("data_origin") or "").strip():
            meas["data_origin"] = infer_data_origin(meas)
    return doc


def infer_evidence_basis(finding: dict, *, material_type: str = "") -> str:
    """Return explicit evidence_basis or infer a sensible default for legacy findings."""
    raw = str(finding.get("evidence_basis") or "").strip()
    if raw in EVIDENCE_BASIS_VALUES:
        return raw
    if finding.get("measurement_ids"):
        return "experimental"
    if material_type == "expert_note":
        return "mechanistic_prior"
    if material_type == "experiment_record":
        return "experimental"
    return "literature_review"


RELATION_LABELS = {
    "supports": "支撑",
    "qualifies": "限定条件",
    "refutes": "反驳",
}

EVIDENCE_ROLES = ("supports", "refutes", "contextualizes")

THREE_LAYER_SCHEMA: dict = {
    "type": "object",
    "additionalProperties": False,
    "required": ["title", "abstract_zh", "study_units", "measurements", "findings", "locators"],
    "properties": {
        "title": {"type": "string", "minLength": 1},
        "abstract_zh": {"type": "string", "minLength": 1},
        "source_meta": {
            "type": ["object", "null"],
            "additionalProperties": False,
            "required": ["original_title", "doi", "year", "venue"],
            "properties": {
                "original_title": {"type": "string"},
                "doi": {"type": "string"},
                "year": {"type": "string"},
                "venue": {"type": "string"},
            },
        },
        "study_units": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": [
                    "unit_id",
                    "ordinal",
                    "question",
                    "design",
                    "summary",
                    "limit_text",
                    "samples",
                ],
                "properties": {
                    "unit_id": {"type": "string", "minLength": 1},
                    "ordinal": {"type": "integer", "minimum": 1},
                    "question": {"type": "string", "minLength": 1},
                    "design": {"type": "string", "minLength": 1},
                    "summary": {"type": "string", "minLength": 1},
                    "limit_text": {"type": "string"},
                    "samples": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["sample_id", "name", "role", "composition"],
                            "properties": {
                                "sample_id": {"type": "string", "minLength": 1},
                                "name": {"type": "string", "minLength": 1},
                                "role": {"type": "string"},
                                "composition": {"type": "string"},
                                "process_route": {"type": "string"},
                                "material_family": {"type": "string"},
                                "sample_type": {
                                    "type": "string",
                                    "enum": list(SAMPLE_TYPE_VALUES),
                                },
                                "ingredients": {
                                    "type": "array",
                                    "items": {
                                        "type": "object",
                                        "additionalProperties": False,
                                        "required": [
                                            "name",
                                            "role",
                                            "grade",
                                            "amount_text",
                                            "unit",
                                            "is_variable",
                                        ],
                                        "properties": {
                                            "name": {"type": "string", "minLength": 1},
                                            "role": {"type": "string"},
                                            "grade": {"type": "string"},
                                            "amount_text": {"type": "string"},
                                            "unit": {"type": "string"},
                                            "is_variable": {"type": "boolean"},
                                        },
                                    },
                                },
                                "process_params": {
                                    "type": "array",
                                    "items": {
                                        "type": "object",
                                        "additionalProperties": False,
                                        "required": ["stage", "param", "value_text", "unit"],
                                        "properties": {
                                            "stage": {"type": "string"},
                                            "param": {"type": "string", "minLength": 1},
                                            "value_text": {"type": "string", "minLength": 1},
                                            "unit": {"type": "string"},
                                        },
                                    },
                                },
                            },
                        },
                    },
                    "figure": {
                        "type": ["object", "null"],
                        "additionalProperties": False,
                        "required": ["caption", "locator_id"],
                        "properties": {
                            "caption": {"type": "string"},
                            "locator_id": {"type": "string", "minLength": 1},
                        },
                    },
                },
            },
        },
        "measurements": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": [
                    "measurement_id",
                    "unit_id",
                    "sample_id",
                    "metric",
                    "value_text",
                    "unit",
                    "conditions",
                    "baseline_delta",
                    "locator_ids",
                ],
                "properties": {
                    "measurement_id": {"type": "string", "minLength": 1},
                    "unit_id": {"type": "string", "minLength": 1},
                    "sample_id": {"type": "string", "minLength": 1},
                    "metric": {"type": "string", "minLength": 1},
                    "value_text": {"type": "string", "minLength": 1},
                    "unit": {"type": "string"},
                    "conditions": {"type": "string"},
                    "baseline_delta": {"type": "string"},
                    "data_origin": {"type": "string", "enum": list(DATA_ORIGIN_VALUES)},
                    "locator_ids": {"type": "array", "minItems": 1, "items": {"type": "string"}},
                },
            },
        },
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": [
                    "finding_id",
                    "unit_id",
                    "relation_to_l1",
                    "statement",
                    "conditions",
                    "assessment",
                    "assessment_rationale",
                    "measurement_ids",
                    "locator_ids",
                ],
                "properties": {
                    "finding_id": {"type": "string", "minLength": 1},
                    "unit_id": {"type": "string", "minLength": 1},
                    "relation_to_l1": {
                        "type": "string",
                        "enum": ["supports", "qualifies", "refutes"],
                    },
                    "statement": {"type": "string", "minLength": 1},
                    "conditions": {"type": "string"},
                    "assessment": {"type": "string", "enum": list(ASSESSMENT_VALUES)},
                    "assessment_rationale": {"type": "string"},
                    "evidence_basis": {"type": "string", "enum": list(EVIDENCE_BASIS_VALUES)},
                    "measurement_ids": {"type": "array", "items": {"type": "string"}},
                    "locator_ids": {"type": "array", "minItems": 1, "items": {"type": "string"}},
                },
            },
        },
        "locators": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["locator_id", "page", "section", "quote", "evidence_role"],
                "properties": {
                    "locator_id": {"type": "string", "minLength": 1},
                    "page": {"type": "integer", "minimum": 1},
                    "section": {"type": "string"},
                    "quote": {"type": "string", "minLength": 1},
                    "evidence_role": {"type": "string", "enum": list(EVIDENCE_ROLES)},
                },
            },
        },
    },
}

AUDIT_REPORT_SCHEMA: dict = {
    "type": "object",
    "additionalProperties": False,
    "required": ["precision_rate", "recall_rate", "summary", "flagged_items", "missed_candidates"],
    "properties": {
        "precision_rate": {"type": "number", "minimum": 0, "maximum": 1},
        "recall_rate": {"type": "number", "minimum": 0, "maximum": 1},
        "summary": {"type": "string", "minLength": 1},
        "flagged_items": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["target_id", "issue", "page", "suggested_fix"],
                "properties": {
                    "target_id": {"type": "string"},
                    "issue": {"type": "string"},
                    "page": {"type": "integer", "minimum": 1},
                    "suggested_fix": {"type": "string"},
                },
            },
        },
        "missed_candidates": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["description", "page", "quote"],
                "properties": {
                    "description": {"type": "string"},
                    "page": {"type": "integer", "minimum": 1},
                    "quote": {"type": "string"},
                },
            },
        },
    },
}

RD_PLAN_SCHEMA: dict = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "generated_title",
        "hypothesis",
        "evidence_citations",
        "experimental_matrix",
        "test_protocol",
        "success_criteria",
        "risk_boundaries",
    ],
    "properties": {
        "generated_title": {"type": "string", "minLength": 2},
        "hypothesis": {"type": "string", "minLength": 1},
        "evidence_citations": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["material_id", "item_id", "relevance"],
                "properties": {
                    "material_id": {"type": "string"},
                    "item_id": {"type": "string"},
                    "relevance": {"type": "string"},
                },
            },
        },
        "experimental_matrix": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["sample_name", "role", "formulation_or_process", "expected_effect"],
                "properties": {
                    "sample_name": {"type": "string", "minLength": 1},
                    "role": {"type": "string"},
                    "formulation_or_process": {"type": "string", "minLength": 1},
                    "expected_effect": {"type": "string"},
                },
            },
        },
        "test_protocol": {"type": "string", "minLength": 1},
        "success_criteria": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["metric", "target", "unit", "method"],
                "properties": {
                    "metric": {"type": "string", "minLength": 1},
                    "target": {"type": "string", "minLength": 1},
                    "unit": {"type": "string"},
                    "method": {"type": "string"},
                },
            },
        },
        "risk_boundaries": {"type": "string"},
    },
}

RD_FEEDBACK_EVAL_SCHEMA: dict = {
    "type": "object",
    "additionalProperties": False,
    "required": ["goal_achieved", "evaluation_summary", "next_iteration_advice", "new_material"],
    "properties": {
        "goal_achieved": {"type": "string", "enum": ["achieved", "partial", "not_achieved"]},
        "evaluation_summary": {"type": "string", "minLength": 1},
        "next_iteration_advice": {"type": "string", "minLength": 1},
        "new_material": THREE_LAYER_SCHEMA,
    },
}


def validate_three_layer(doc: object) -> list[str]:
    """Validate structure and L1-L2(measurements+findings)-L3 referential closure."""
    errors: list[str] = []
    if not isinstance(doc, dict):
        return ["三层结构必须是 JSON 对象"]
    if not isinstance(doc.get("title"), str) or not doc["title"].strip():
        errors.append("缺少有效的 title")
    if not isinstance(doc.get("abstract_zh"), str) or not doc["abstract_zh"].strip():
        errors.append("缺少有效的 abstract_zh")
    source_meta = doc.get("source_meta")
    if source_meta is not None:
        if not isinstance(source_meta, dict):
            errors.append("source_meta 必须是对象或 null")
        else:
            allowed_meta = {"original_title", "doi", "year", "venue"}
            extra_keys = set(source_meta.keys()) - allowed_meta
            if extra_keys:
                errors.append(f"source_meta 包含未知字段: {', '.join(sorted(extra_keys))}")
            for mk, mv in source_meta.items():
                if mk in allowed_meta and not isinstance(mv, str):
                    errors.append(f"source_meta.{mk} 必须是字符串")

    locators = doc.get("locators")
    if not isinstance(locators, list) or not locators:
        errors.append("locators 至少需要包含 1 条原文定位")
        locators = []
    locator_ids: set[str] = set()
    for idx, loc in enumerate(locators):
        if not isinstance(loc, dict):
            errors.append(f"locators[{idx}] 必须是对象")
            continue
        lid = loc.get("locator_id")
        if not isinstance(lid, str) or not lid.strip():
            errors.append(f"locators[{idx}] 缺少 locator_id")
        elif lid in locator_ids:
            errors.append(f"locator_id 重复: {lid}")
        else:
            locator_ids.add(lid)
        page = loc.get("page")
        if type(page) is not int or page < 1:
            errors.append(f"locators[{idx}] page 须为正整数")
        if not isinstance(loc.get("quote"), str) or not loc["quote"].strip():
            errors.append(f"locators[{idx}] 缺少 quote 原文引句")
        if loc.get("evidence_role") not in EVIDENCE_ROLES:
            errors.append(f"locators[{idx}] evidence_role 无效")

    units = doc.get("study_units")
    if not isinstance(units, list) or not units:
        errors.append("study_units 至少需要包含 1 个研究单元")
        units = []
    unit_samples: dict[str, set[str]] = {}
    for idx, unit in enumerate(units):
        if not isinstance(unit, dict):
            errors.append(f"study_units[{idx}] 必须是对象")
            continue
        uid = unit.get("unit_id")
        if not isinstance(uid, str) or not uid.strip():
            errors.append(f"study_units[{idx}] 缺少 unit_id")
            continue
        if uid in unit_samples:
            errors.append(f"unit_id 重复: {uid}")
            continue
        for req in ("question", "design", "summary"):
            if not isinstance(unit.get(req), str) or not unit[req].strip():
                errors.append(f"study_units[{idx}] 缺少 {req}")
        if type(unit.get("ordinal")) is not int or unit["ordinal"] < 1:
            errors.append(f"study_units[{idx}] ordinal 须为正整数")
        sample_ids: set[str] = set()
        samples = unit.get("samples")
        if not isinstance(samples, list):
            errors.append(f"study_units[{idx}].samples 必须是数组")
            samples = []
        for s_idx, sample in enumerate(samples):
            if not isinstance(sample, dict):
                errors.append(f"study_units[{idx}].samples[{s_idx}] 必须是对象")
                continue
            sid = sample.get("sample_id")
            if not isinstance(sid, str) or not sid.strip():
                errors.append(f"study_units[{idx}].samples[{s_idx}] 缺少 sample_id")
            elif sid in sample_ids:
                errors.append(f"study_units[{idx}] sample_id 重复: {sid}")
            else:
                sample_ids.add(sid)
            if not isinstance(sample.get("name"), str) or not sample["name"].strip():
                errors.append(f"study_units[{idx}].samples[{s_idx}] 缺少 name")
            for opt_key in ("process_route", "material_family"):
                val = sample.get(opt_key)
                if val is not None and not isinstance(val, str):
                    errors.append(f"study_units[{idx}].samples[{s_idx}].{opt_key} 必须是字符串")
            if "sample_type" in sample and sample.get("sample_type") is not None:
                st = sample.get("sample_type")
                if not isinstance(st, str) or st not in SAMPLE_TYPE_VALUES:
                    errors.append(
                        f"study_units[{idx}].samples[{s_idx}].sample_type {st!r} 不在允许词表中"
                    )
            if "ingredients" in sample and sample.get("ingredients") is not None:
                ings = sample.get("ingredients")
                if not isinstance(ings, list):
                    errors.append(f"study_units[{idx}].samples[{s_idx}].ingredients 必须是数组")
                else:
                    for ing_idx, ing in enumerate(ings):
                        if not isinstance(ing, dict):
                            errors.append(
                                f"study_units[{idx}].samples[{s_idx}].ingredients[{ing_idx}] 必须是对象"
                            )
                            continue
                        extra_ing = set(ing.keys()) - _INGREDIENT_KEYS
                        if extra_ing:
                            errors.append(
                                f"study_units[{idx}].samples[{s_idx}].ingredients[{ing_idx}] 包含未知字段: {', '.join(sorted(extra_ing))}"
                            )
                        if not isinstance(ing.get("name"), str) or not ing["name"].strip():
                            errors.append(
                                f"study_units[{idx}].samples[{s_idx}].ingredients[{ing_idx}] 缺少有效的 name"
                            )
                        for str_key in ("role", "grade", "amount_text", "unit"):
                            if str_key in ing and not isinstance(ing.get(str_key), str):
                                errors.append(
                                    f"study_units[{idx}].samples[{s_idx}].ingredients[{ing_idx}].{str_key} 必须是字符串"
                                )
                        if "is_variable" in ing and not isinstance(ing.get("is_variable"), bool):
                            errors.append(
                                f"study_units[{idx}].samples[{s_idx}].ingredients[{ing_idx}].is_variable 必须是布尔值"
                            )
            if "process_params" in sample and sample.get("process_params") is not None:
                pps = sample.get("process_params")
                if not isinstance(pps, list):
                    errors.append(f"study_units[{idx}].samples[{s_idx}].process_params 必须是数组")
                else:
                    for pp_idx, pp in enumerate(pps):
                        if not isinstance(pp, dict):
                            errors.append(
                                f"study_units[{idx}].samples[{s_idx}].process_params[{pp_idx}] 必须是对象"
                            )
                            continue
                        extra_pp = set(pp.keys()) - _PROCESS_PARAM_KEYS
                        if extra_pp:
                            errors.append(
                                f"study_units[{idx}].samples[{s_idx}].process_params[{pp_idx}] 包含未知字段: {', '.join(sorted(extra_pp))}"
                            )
                        if not isinstance(pp.get("param"), str) or not pp["param"].strip():
                            errors.append(
                                f"study_units[{idx}].samples[{s_idx}].process_params[{pp_idx}] 缺少有效的 param"
                            )
                        if (
                            not isinstance(pp.get("value_text"), str)
                            or not pp["value_text"].strip()
                        ):
                            errors.append(
                                f"study_units[{idx}].samples[{s_idx}].process_params[{pp_idx}] 缺少有效的 value_text"
                            )
                        for str_key in ("stage", "unit"):
                            if str_key in pp and not isinstance(pp.get(str_key), str):
                                errors.append(
                                    f"study_units[{idx}].samples[{s_idx}].process_params[{pp_idx}].{str_key} 必须是字符串"
                                )
        unit_samples[uid] = sample_ids
        fig = unit.get("figure")
        if fig is not None and (
            not isinstance(fig, dict) or fig.get("locator_id") not in locator_ids
        ):
            errors.append(f"study_units[{idx}].figure.locator_id 未指向有效的 L3 locator")

    measurements = doc.get("measurements")
    if not isinstance(measurements, list):
        errors.append("measurements 必须是数组")
        measurements = []
    measurement_ids: set[str] = set()
    for idx, meas in enumerate(measurements):
        if not isinstance(meas, dict):
            errors.append(f"measurements[{idx}] 必须是对象")
            continue
        mid = meas.get("measurement_id")
        if not isinstance(mid, str) or not mid.strip():
            errors.append(f"measurements[{idx}] 缺少 measurement_id")
        elif mid in measurement_ids:
            errors.append(f"measurement_id 重复: {mid}")
        else:
            measurement_ids.add(mid)
        uid = meas.get("unit_id")
        if uid not in unit_samples:
            errors.append(f"measurements[{idx}] unit_id {uid!r} 未指向有效的 L1 study_unit")
        elif meas.get("sample_id") not in unit_samples[uid]:
            errors.append(f"measurements[{idx}] sample_id {meas.get('sample_id')!r} 不属于 {uid}")
        for req in ("metric", "value_text"):
            if not isinstance(meas.get(req), str) or not meas[req].strip():
                errors.append(f"measurements[{idx}] 缺少 {req}")
        if "data_origin" in meas and meas.get("data_origin") is not None:
            origin = meas.get("data_origin")
            if not isinstance(origin, str) or origin not in DATA_ORIGIN_VALUES:
                errors.append(f"measurements[{idx}] data_origin {origin!r} 不在允许词表中")
        lids = meas.get("locator_ids")
        if not isinstance(lids, list) or not lids:
            errors.append(f"measurements[{idx}] locator_ids 至少需要 1 个有效 L3 定位")
        else:
            for lid in lids:
                if lid not in locator_ids:
                    errors.append(f"measurements[{idx}] locator_id {lid!r} 未指向有效的 L3 locator")

    findings = doc.get("findings")
    if not isinstance(findings, list):
        errors.append("findings 必须是数组")
        findings = []
    finding_ids: set[str] = set()
    for idx, fnd in enumerate(findings):
        if not isinstance(fnd, dict):
            errors.append(f"findings[{idx}] 必须是对象")
            continue
        fid = fnd.get("finding_id")
        if not isinstance(fid, str) or not fid.strip():
            errors.append(f"findings[{idx}] 缺少 finding_id")
        elif fid in finding_ids:
            errors.append(f"finding_id 重复: {fid}")
        else:
            finding_ids.add(fid)
        uid = fnd.get("unit_id")
        if uid not in unit_samples:
            errors.append(f"findings[{idx}] unit_id {uid!r} 未指向有效的 L1 study_unit")
        if fnd.get("relation_to_l1") not in RELATION_LABELS:
            errors.append(f"findings[{idx}] relation_to_l1 无效")
        if fnd.get("assessment") not in ASSESSMENT_VALUES:
            errors.append(f"findings[{idx}] assessment {fnd.get('assessment')!r} 不在允许词表中")
        if "evidence_basis" in fnd and fnd.get("evidence_basis") is not None:
            eb = fnd.get("evidence_basis")
            if not isinstance(eb, str) or eb not in EVIDENCE_BASIS_VALUES:
                errors.append(f"findings[{idx}] evidence_basis {eb!r} 不在允许词表中")
        if not isinstance(fnd.get("statement"), str) or not fnd["statement"].strip():
            errors.append(f"findings[{idx}] 缺少 statement")
        mids = fnd.get("measurement_ids")
        if not isinstance(mids, list):
            errors.append(f"findings[{idx}].measurement_ids 必须是数组")
        else:
            for mid in mids:
                if mid not in measurement_ids:
                    errors.append(f"findings[{idx}] measurement_id {mid!r} 不存在")
        lids = fnd.get("locator_ids")
        if not isinstance(lids, list) or not lids:
            errors.append(f"findings[{idx}] locator_ids 至少需要 1 个有效 L3 定位")
        else:
            for lid in lids:
                if lid not in locator_ids:
                    errors.append(f"findings[{idx}] locator_id {lid!r} 未指向有效的 L3 locator")
    return errors


def validate_audit_report(doc: object) -> list[str]:
    errors: list[str] = []
    if not isinstance(doc, dict):
        return ["核验报告必须是 JSON 对象"]
    for key in ("precision_rate", "recall_rate"):
        val = doc.get(key)
        if not isinstance(val, (int, float)) or isinstance(val, bool) or not 0 <= float(val) <= 1:
            errors.append(f"{key} 必须是 0 到 1 之间的数值")
    if not isinstance(doc.get("summary"), str) or not doc["summary"].strip():
        errors.append("缺少 summary")
    for key in ("flagged_items", "missed_candidates"):
        if not isinstance(doc.get(key), list):
            errors.append(f"{key} 必须是数组")
    return errors


def validate_rd_plan(doc: object) -> list[str]:
    errors: list[str] = []
    if not isinstance(doc, dict):
        return ["研发方案必须是 JSON 对象"]
    for key in ("generated_title", "hypothesis", "test_protocol"):
        if not isinstance(doc.get(key), str) or not doc[key].strip():
            errors.append(f"缺少 {key}")
    for key in ("experimental_matrix", "success_criteria"):
        val = doc.get(key)
        if not isinstance(val, list) or not val:
            errors.append(f"{key} 至少需要 1 项")
    return errors


def validate_rd_feedback_eval(doc: object) -> list[str]:
    errors: list[str] = []
    if not isinstance(doc, dict):
        return ["回流评估必须是 JSON 对象"]
    if doc.get("goal_achieved") not in ("achieved", "partial", "not_achieved"):
        errors.append("goal_achieved 无效")
    for key in ("evaluation_summary", "next_iteration_advice"):
        if not isinstance(doc.get(key), str) or not doc[key].strip():
            errors.append(f"缺少 {key}")
    errors.extend(validate_three_layer(doc.get("new_material")))
    return errors


METRIC_ZH_MAP = {
    "thermal_shrinkage": "热收缩率",
    "ionic_conductivity": "离子电导率",
    "capacity_retention": "容量保持率",
    "capacity_retention_lower_bound": "容量保持率",
    "electrolyte_uptake": "吸液率",
    "电解液吸液率": "吸液率",
    "浸润后离子电导率": "离子电导率",
    "mole_percent_uptake": "摩尔吸液率",
    "compression_set": "压缩永久变形",
    "swelling_ratio": "溶胀率",
    "crosslink_density": "交联密度",
    "elongation_at_break": "断裂伸长率",
    "拉断伸长率": "断裂伸长率",
    "tensile_strength": "拉伸强度",
    "maximum_torque": "最大转矩",
    "delta_torque": "转矩差值",
    "optimal_cure_time": "正硫化时间",
    "eucar_level": "EUCAR 溶胀等级",
    "coring_incidence": "落屑发生率",
    "穿刺落屑发生率": "落屑发生率",
    "橡胶落屑发生率": "落屑发生率",
    "橡胶落屑总体发生率": "落屑发生率",
    "particle_width": "平均颗粒宽度",
    "storage_modulus": "储能模量",
    "modulus": "模量",
    "resilience": "回弹性",
    "average_cell_size": "平均泡孔尺寸",
    "capacity": "比容量",
    "discharge_capacity": "放电比容量",
    "200次循环容量保持率": "容量保持率",
    "rate_capacity_ratio": "高倍率相对容量",
    "rate_capacity_relative_to_0_2C": "高倍率相对容量",
    "gurley_number": "透气度",
    "透气度 (Gurley)": "透气度",
    "lithium_transference_number": "锂离子迁移数",
    "melting_temperature": "熔融温度",
    "onset_temperature": "起始分解温度",
    "nonlinearity_threshold_strain_amplitude": "非线性阈值应变幅值",
    "oxygen_permeability": "氧气透过率",
    "self-extinguishing_time": "自熄时间",
    "thermal_puncture_strength": "热穿刺强度",
    "thermal_retention": "热稳定保持率",
    "total_ionic_conductance": "总离子电导",
    "thickness": "厚度",
    "total_thickness": "隔膜总厚度",
    "substrate_thickness": "基底厚度",
    "bare_thickness": "基底厚度",
    "coating_thickness": "涂层厚度",
    "modification_layer_thickness": "改性层厚度",
    "porosity": "孔隙率",
    "pore_size": "平均孔径",
    "contact_angle": "接触角",
    "puncture_strength": "穿刺强度",
    "puncture_force": "穿刺力",
    "coulombic_efficiency": "库仑效率",
    "initial_coulombic_efficiency": "首次库仑效率",
    "decomposition_temperature": "分解温度",
    "melting_decomposition_temperature": "熔融/分解温度",
    "shore_a_hardness": "邵氏A硬度",
    "hardness": "邵氏A硬度",
    "self_sealing": "自密封性",
}

ROLE_ZH_MAP = {
    "control": "对照组",
    "treatment": "实验组",
    "reference": "参比组",
    "blank": "空白组",
}

_SOLVENT_ZH_MAP = {
    "toluene": "甲苯",
    "cyclohexane": "环己烷",
    "heptane": "正庚烷",
    "water": "去离子水",
    "ethanol": "乙醇",
}


def humanize_metric(text: str) -> str:
    cleaned = (text or "").strip()
    if cleaned in METRIC_ZH_MAP:
        return METRIC_ZH_MAP[cleaned]
    stripped, _ = strip_metric_unit_parens(cleaned)
    return METRIC_ZH_MAP.get(stripped, stripped)


def humanize_role(text: str) -> str:
    cleaned = (text or "").strip()
    return ROLE_ZH_MAP.get(cleaned.lower(), cleaned)


def humanize_conditions(text: str) -> str:
    cleaned = (text or "").strip()
    if not cleaned or "=" not in cleaned:
        return cleaned
    # Split on ", " only when followed by key=
    parts = [p.strip() for p in re.split(r",\s*(?=[A-Za-z_][A-Za-z0-9_]*=)", cleaned) if p.strip()]
    kv: dict[str, str] = {}
    extras: list[str] = []
    for part in parts:
        if "=" not in part:
            extras.append(part)
            continue
        k, v = part.split("=", 1)
        kv[k.strip()] = v.strip()

    out: list[str] = []
    if "temperature" in kv:
        unit = kv.pop("temperature_unit", "")
        unit_sym = "°C" if unit in ("degC", "C", "℃", "") else unit
        out.append(f"{kv.pop('temperature')} {unit_sym}".strip())
    else:
        kv.pop("temperature_unit", None)

    if "duration" in kv:
        out.append(kv.pop("duration"))
    if "solvent" in kv:
        sol = kv.pop("solvent")
        out.append(_SOLVENT_ZH_MAP.get(sol.lower(), sol))
    if "atmosphere" in kv:
        out.append(f"{kv.pop('atmosphere')} 气氛")
    if "charge_rate" in kv or "discharge_rate" in kv:
        cr = kv.pop("charge_rate", "")
        dr = kv.pop("discharge_rate", "")
        if cr and dr and cr == dr:
            out.append(f"{cr} 充放")
        elif cr and dr:
            out.append(f"{cr} 充电 / {dr} 放电")
        elif cr:
            out.append(f"{cr} 充电")
        elif dr:
            out.append(f"{dr} 放电")
    if "cycle_number" in kv:
        out.append(f"{kv.pop('cycle_number')} 次循环")
    if "voltage_range" in kv:
        vr = kv.pop("voltage_range").strip("[]").replace(",", "–").replace(" ", "")
        out.append(f"{vr} V")
    if "electrolyte" in kv:
        out.append(f"电解液：{kv.pop('electrolyte')}")
    for key in ("regime", "state", "description"):
        if key in kv and kv[key]:
            out.append(kv.pop(key))
    for k, v in kv.items():
        if v:
            out.append(f"{k}: {v}")
    out.extend(extras)
    return " · ".join(out) if out else cleaned
