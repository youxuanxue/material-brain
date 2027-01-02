"""Orthogonal 3-layer schemas and deterministic closure validators for MB (MaterialBrain)."""

from __future__ import annotations

import copy
import math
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

EVIDENCE_PROFILE_KEYS = (
    "control_adequacy",
    "repeatability",
    "variable_control",
)
_EVIDENCE_PROFILE_KEY_SET = frozenset(EVIDENCE_PROFILE_KEYS)

EVIDENCE_PROFILE_VALUES = {
    "control_adequacy": ("complete", "partial", "none"),
    "repeatability": ("replicated_with_error", "replicated_no_error", "single_or_unreported"),
    "variable_control": ("single_variable", "multi_variable_coupled", "unclear"),
}

EVIDENCE_PROFILE_LABELS = {
    "control_adequacy": {
        "label": "对照充分性",
        "values": {
            "complete": "对照完整",
            "partial": "部分对照",
            "none": "缺对照",
        },
    },
    "repeatability": {
        "label": "重复与误差",
        "values": {
            "replicated_with_error": "含重复与误差",
            "replicated_no_error": "含重复无误差",
            "single_or_unreported": "单次或未报告",
        },
    },
    "variable_control": {
        "label": "变量控制",
        "values": {
            "single_variable": "单变量受控",
            "multi_variable_coupled": "多变量耦合",
            "unclear": "未说明",
        },
    },
}

AUDIT_SEVERITY_VALUES = (
    "P0_fact_error",
    "P1_key_omission",
    "P2_minor",
)

AUDIT_SEVERITY_LABELS = {
    "P0_fact_error": "P0 事实/口径硬伤",
    "P1_key_omission": "P1 关键遗漏",
    "P2_minor": "P2 细节完善",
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
    "text_reported",
    "vendor_spec",
    "plot_estimated",
    "model_predicted",
    "derived",
)

DATA_ORIGIN_LABELS = {
    "table_measured": "表格实测",
    "text_reported": "正文报告",
    "vendor_spec": "厂商/材料规格",
    "plot_estimated": "图表估读",
    "model_predicted": "模型预测",
    "derived": "推导计算",
}

TEST_SYSTEM_TYPES = (
    "half_cell",
    "full_cell",
    "symmetric_cell",
    "ionic_conductivity_cell",
    "lsv_cv_cell",
    "pouch_cell",
    "other",
)

TEST_SYSTEM_TYPE_LABELS = {
    "half_cell": "半电池",
    "full_cell": "全电池",
    "symmetric_cell": "对称电池",
    "ionic_conductivity_cell": "离子电导率测试池",
    "lsv_cv_cell": "电化学窗口测试池",
    "pouch_cell": "软包电池",
    "other": "其他测试体系",
}

MEASUREMENT_OBJECT_VALUES = (
    "substrate",
    "raw_material",
    "slurry",
    "coating_layer",
    "interface",
    "composite_separator",
    "separator_electrolyte",
    "cell",
    "bulk_compound",
    "other",
)

MEASUREMENT_OBJECT_LABELS = {
    "substrate": "基膜/基底",
    "raw_material": "原料/填料",
    "slurry": "浆料",
    "coating_layer": "涂层/改性层",
    "interface": "界面",
    "composite_separator": "复合隔膜",
    "separator_electrolyte": "隔膜-电解液体系",
    "cell": "电池器件",
    "bulk_compound": "混炼胶/本体材料",
    "other": "其他对象",
}

METRIC_DIRECTION_VALUES = (
    "higher_is_better",
    "lower_is_better",
    "target_range",
    "neutral",
)

METRIC_DIRECTION_LABELS = {
    "higher_is_better": "越高越好",
    "lower_is_better": "越低越好",
    "target_range": "目标区间",
    "neutral": "中性/视工况",
}

METRIC_DIRECTION_MAP = {
    "ionic_conductivity": "higher_is_better",
    "离子电导率": "higher_is_better",
    "total_ionic_conductance": "higher_is_better",
    "总离子电导": "higher_is_better",
    "lithium_transference_number": "higher_is_better",
    "锂离子迁移数": "higher_is_better",
    "electrolyte_uptake": "higher_is_better",
    "吸液率": "higher_is_better",
    "mole_percent_uptake": "higher_is_better",
    "摩尔吸液率": "higher_is_better",
    "puncture_strength": "higher_is_better",
    "穿刺强度": "higher_is_better",
    "puncture_force": "higher_is_better",
    "穿刺力": "higher_is_better",
    "thermal_puncture_strength": "higher_is_better",
    "热穿刺强度": "higher_is_better",
    "tensile_strength": "higher_is_better",
    "拉伸强度": "higher_is_better",
    "elongation_at_break": "higher_is_better",
    "断裂伸长率": "higher_is_better",
    "peel_strength": "higher_is_better",
    "剥离强度": "higher_is_better",
    "storage_modulus": "higher_is_better",
    "储能模量": "higher_is_better",
    "modulus": "higher_is_better",
    "模量": "higher_is_better",
    "resilience": "higher_is_better",
    "回弹性": "higher_is_better",
    "capacity": "higher_is_better",
    "比容量": "higher_is_better",
    "discharge_capacity": "higher_is_better",
    "放电比容量": "higher_is_better",
    "初始放电容量": "higher_is_better",
    "capacity_retention": "higher_is_better",
    "容量保持率": "higher_is_better",
    "capacity_retention_lower_bound": "higher_is_better",
    "coulombic_efficiency": "higher_is_better",
    "库仑效率": "higher_is_better",
    "initial_coulombic_efficiency": "higher_is_better",
    "首次库仑效率": "higher_is_better",
    "rate_capacity_ratio": "higher_is_better",
    "高倍率相对容量": "higher_is_better",
    "melting_temperature": "higher_is_better",
    "熔融温度": "higher_is_better",
    "onset_temperature": "higher_is_better",
    "起始分解温度": "higher_is_better",
    "decomposition_temperature": "higher_is_better",
    "分解温度": "higher_is_better",
    "melting_decomposition_temperature": "higher_is_better",
    "熔融/分解温度": "higher_is_better",
    "thermal_retention": "higher_is_better",
    "热稳定保持率": "higher_is_better",
    "thermal_shrinkage": "lower_is_better",
    "热收缩率": "lower_is_better",
    "contact_angle": "lower_is_better",
    "接触角": "lower_is_better",
    "gurley_number": "lower_is_better",
    "透气度": "lower_is_better",
    "self-extinguishing_time": "lower_is_better",
    "自熄时间": "lower_is_better",
    "compression_set": "lower_is_better",
    "压缩永久变形": "lower_is_better",
    "swelling_ratio": "lower_is_better",
    "溶胀率": "lower_is_better",
    "eucar_level": "lower_is_better",
    "eucar 溶胀等级": "lower_is_better",
    "coring_incidence": "lower_is_better",
    "落屑发生率": "lower_is_better",
    "thickness": "target_range",
    "厚度": "target_range",
    "total_thickness": "target_range",
    "隔膜总厚度": "target_range",
    "substrate_thickness": "target_range",
    "基底厚度": "target_range",
    "bare_thickness": "target_range",
    "coating_thickness": "target_range",
    "涂层厚度": "target_range",
    "modification_layer_thickness": "target_range",
    "改性层厚度": "target_range",
    "porosity": "target_range",
    "孔隙率": "target_range",
    "pore_size": "target_range",
    "平均孔径": "target_range",
    "coating_loading": "target_range",
    "涂层负载量": "target_range",
    "shore_a_hardness": "target_range",
    "邵氏a硬度": "target_range",
    "hardness": "target_range",
    "crosslink_density": "target_range",
    "交联密度": "target_range",
    "optimal_cure_time": "target_range",
    "正硫化时间": "target_range",
    "maximum_torque": "target_range",
    "最大转矩": "target_range",
    "delta_torque": "target_range",
    "转矩差值": "target_range",
    "average_cell_size": "neutral",
    "平均泡孔尺寸": "neutral",
    "particle_width": "neutral",
    "平均颗粒宽度": "neutral",
    "nonlinearity_threshold_strain_amplitude": "neutral",
    "非线性阈值应变幅值": "neutral",
    "oxygen_permeability": "neutral",
    "氧气透过率": "neutral",
}

CLAIM_TYPE_VALUES = (
    "experimental_finding",
    "mechanistic_explanation",
    "author_speculation",
    "design_guideline",
)

CLAIM_TYPE_LABELS = {
    "experimental_finding": "实验实测结论",
    "mechanistic_explanation": "机理解释",
    "author_speculation": "作者推测/假说",
    "design_guideline": "设计准则/经验规律",
}

_INGREDIENT_KEYS = frozenset(
    {"name", "role", "grade", "specs", "amount_text", "unit", "is_variable", "properties"}
)
_INGREDIENT_PROP_KEYS = frozenset({"prop", "value_text", "unit", "value_num"})
_PROCESS_PARAM_KEYS = frozenset({"stage", "param", "value_text", "unit"})
_TEST_SYSTEM_KEYS = frozenset(
    {
        "system_id",
        "name",
        "system_type",
        "cathode",
        "anode",
        "electrolyte",
        "test_conditions",
        "missing_info",
    }
)
EVIDENCE_QUALITY_KEYS = (
    "evidence_type",
    "control_adequacy",
    "repeatability",
    "variable_control",
    "consistency",
    "applicability",
)
_EVIDENCE_QUALITY_KEY_SET = frozenset(EVIDENCE_QUALITY_KEYS)
_OBSERVATION_KEYS = frozenset(
    {
        "observation_id",
        "unit_id",
        "sample_ids",
        "method",
        "observation_object",
        "summary",
        "conditions",
        "test_system_id",
        "locator_ids",
    }
)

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

_VENDOR_SPEC_HINTS = (
    "厂商规格",
    "商用规格",
    "供应商规格",
    "vendor_spec",
)

_TEXT_REPORTED_HINTS = (
    "正文报告",
    "正文说明",
    "text_reported",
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
    if any(tok in cond_low for tok in _VENDOR_SPEC_HINTS):
        return "vendor_spec"
    if any(tok in cond_low for tok in _TEXT_REPORTED_HINTS):
        return "text_reported"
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


def infer_metric_direction(metric: str) -> str:
    """Infer optimization direction for a metric name using METRIC_DIRECTION_MAP and keyword heuristics."""
    raw = (metric or "").strip()
    if not raw:
        return "neutral"
    stripped, _ = strip_metric_unit_parens(raw)
    zh_name = humanize_metric(stripped)
    for cand in (raw, raw.lower(), stripped, stripped.lower(), zh_name, zh_name.lower()):
        if cand in METRIC_DIRECTION_MAP:
            return METRIC_DIRECTION_MAP[cand]
    low = f"{stripped.lower()} {zh_name.lower()}"
    if any(
        tok in low
        for tok in (
            "热收缩",
            "shrinkage",
            "接触角",
            "contact_angle",
            "自熄",
            "self-extinguishing",
            "set ",
            "gurley",
            "透气度",
            "阻抗",
            "resistance",
            "过电位",
            "overpotential",
            "永久变形",
            "落屑",
            "溶胀",
        )
    ):
        return "lower_is_better"
    if any(
        tok in low
        for tok in (
            "电导率",
            "conductivity",
            "迁移数",
            "transference",
            "容量保持",
            "retention",
            "库仑效率",
            "coulombic",
            "穿刺",
            "puncture",
            "拉伸强度",
            "tensile",
            "剥离",
            "peel",
            "吸液",
            "uptake",
            "比容量",
            "capacity",
            "分解温度",
            "熔融温度",
            "电化学窗口",
        )
    ):
        return "higher_is_better"
    if any(
        tok in low
        for tok in (
            "厚度",
            "thickness",
            "孔隙率",
            "porosity",
            "孔径",
            "pore_size",
            "负载量",
            "loading",
            "硬度",
        )
    ):
        return "target_range"
    return "neutral"


_APPROX_PREFIX_RE = re.compile(r"^\s*(约|≈|~|approx\.?|circa)\s*(.+)$", re.IGNORECASE)
_NUM_SCI_RE = re.compile(
    r"^\s*([+-]?\d+(?:\.\d+)?)\s*(?:[×xX*]\s*10\s*\^?\s*([+-]?\d+)|[eE]([+-]?\d+))?\s*$"
)


def parse_numeric_value(value_text: str) -> tuple[float | None, bool]:
    """Parse a scalar or scientific-notation string, returning (float_or_none, has_approx_prefix)."""
    raw = (value_text or "").strip().replace("−", "-").replace(",", "")
    if not raw:
        return None, False
    is_approx = False
    m_approx = _APPROX_PREFIX_RE.match(raw)
    if m_approx:
        is_approx = True
        raw = m_approx.group(2).strip()
    m = _NUM_SCI_RE.match(raw)
    if not m:
        return None, is_approx
    base = float(m.group(1))
    exp_str = m.group(2) if m.group(2) is not None else m.group(3)
    if exp_str is not None:
        try:
            val = base * (10.0 ** int(exp_str))
        except OverflowError:
            return None, is_approx
        if not math.isfinite(val):
            return None, is_approx
        return val, is_approx
    if not math.isfinite(base):
        return None, is_approx
    return base, is_approx


def sanitize_three_layer_metrics(doc: object) -> object:
    """Deterministically normalize measurement metrics, origins, directions, and numeric fields."""
    if not isinstance(doc, dict):
        return doc
    units = doc.get("study_units")
    if isinstance(units, list):
        for unit in units:
            if not isinstance(unit, dict):
                continue
            samples = unit.get("samples")
            if not isinstance(samples, list):
                continue
            for sample in samples:
                if not isinstance(sample, dict):
                    continue
                ings = sample.get("ingredients")
                if not isinstance(ings, list):
                    continue
                for ing in ings:
                    if not isinstance(ing, dict):
                        continue
                    props = ing.get("properties")
                    if not isinstance(props, list):
                        continue
                    for prop_item in props:
                        if not isinstance(prop_item, dict):
                            continue
                        if prop_item.get("value_num") is None:
                            parsed_num, _ = parse_numeric_value(
                                str(prop_item.get("value_text") or "")
                            )
                            if parsed_num is not None:
                                prop_item["value_num"] = parsed_num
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
        cur_dir = str(meas.get("metric_direction") or "").strip()
        if cur_dir not in METRIC_DIRECTION_VALUES:
            meas["metric_direction"] = infer_metric_direction(str(meas.get("metric") or ""))
        parsed_num, has_approx = parse_numeric_value(str(meas.get("value_text") or ""))
        if has_approx:
            meas["is_approx"] = True
        if meas.get("value_num") is None and parsed_num is not None:
            meas["value_num"] = parsed_num
    return doc


def infer_evidence_basis(finding: dict, *, material_type: str = "") -> str:
    """Return explicit evidence_basis or infer a sensible default for legacy findings."""
    raw = str(finding.get("evidence_basis") or "").strip()
    if raw in EVIDENCE_BASIS_VALUES:
        return raw
    if finding.get("measurement_ids") or finding.get("observation_ids"):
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
        "test_systems": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["system_id", "name", "system_type"],
                "properties": {
                    "system_id": {"type": "string", "minLength": 1},
                    "name": {"type": "string", "minLength": 1},
                    "system_type": {"type": "string", "enum": list(TEST_SYSTEM_TYPES)},
                    "cathode": {"type": "string"},
                    "anode": {"type": "string"},
                    "electrolyte": {"type": "string"},
                    "test_conditions": {"type": "string"},
                    "missing_info": {"type": "string"},
                },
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
                    "confounders": {"type": "string"},
                    "missing_params": {"type": "array", "items": {"type": "string"}},
                    "evidence_profile": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {
                            "control_adequacy": {
                                "type": "string",
                                "enum": list(EVIDENCE_PROFILE_VALUES["control_adequacy"]),
                            },
                            "repeatability": {
                                "type": "string",
                                "enum": list(EVIDENCE_PROFILE_VALUES["repeatability"]),
                            },
                            "variable_control": {
                                "type": "string",
                                "enum": list(EVIDENCE_PROFILE_VALUES["variable_control"]),
                            },
                        },
                    },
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
                                "modification_tags": {
                                    "type": "array",
                                    "items": {"type": "string"},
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
                                            "specs": {"type": "string"},
                                            "properties": {
                                                "type": "array",
                                                "items": {
                                                    "type": "object",
                                                    "additionalProperties": False,
                                                    "required": ["prop", "value_text", "unit"],
                                                    "properties": {
                                                        "prop": {"type": "string", "minLength": 1},
                                                        "value_text": {
                                                            "type": "string",
                                                            "minLength": 1,
                                                        },
                                                        "unit": {"type": "string"},
                                                        "value_num": {
                                                            "type": ["number", "null"],
                                                        },
                                                    },
                                                },
                                            },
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
                    "value_num": {"type": ["number", "null"]},
                    "is_approx": {"type": "boolean"},
                    "uncertainty": {"type": "string"},
                    "replicates": {"type": "string"},
                    "unit": {"type": "string"},
                    "conditions": {"type": "string"},
                    "baseline_delta": {"type": "string"},
                    "data_origin": {"type": "string", "enum": list(DATA_ORIGIN_VALUES)},
                    "measurement_object": {
                        "type": "string",
                        "enum": list(MEASUREMENT_OBJECT_VALUES),
                    },
                    "measurement_basis": {"type": "string"},
                    "test_system_id": {"type": "string"},
                    "metric_direction": {
                        "type": "string",
                        "enum": list(METRIC_DIRECTION_VALUES),
                    },
                    "locator_ids": {"type": "array", "minItems": 1, "items": {"type": "string"}},
                },
            },
        },
        "observations": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": [
                    "observation_id",
                    "unit_id",
                    "sample_ids",
                    "method",
                    "summary",
                    "locator_ids",
                ],
                "properties": {
                    "observation_id": {"type": "string", "minLength": 1},
                    "unit_id": {"type": "string", "minLength": 1},
                    "sample_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    "method": {"type": "string", "minLength": 1},
                    "observation_object": {
                        "type": "string",
                        "enum": list(MEASUREMENT_OBJECT_VALUES),
                    },
                    "summary": {"type": "string", "minLength": 1},
                    "conditions": {"type": "string"},
                    "test_system_id": {"type": "string"},
                    "locator_ids": {
                        "type": "array",
                        "minItems": 1,
                        "items": {"type": "string"},
                    },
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
                    "evidence_quality": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": list(EVIDENCE_QUALITY_KEYS),
                        "properties": {
                            "evidence_type": {"type": "string"},
                            "control_adequacy": {"type": "string"},
                            "repeatability": {"type": "string"},
                            "variable_control": {"type": "string"},
                            "consistency": {"type": "string"},
                            "applicability": {"type": "string"},
                        },
                    },
                    "evidence_basis": {"type": "string", "enum": list(EVIDENCE_BASIS_VALUES)},
                    "claim_type": {"type": "string", "enum": list(CLAIM_TYPE_VALUES)},
                    "applicable_scope": {"type": "string"},
                    "confounder_note": {"type": "string"},
                    "measurement_ids": {"type": "array", "items": {"type": "string"}},
                    "observation_ids": {"type": "array", "items": {"type": "string"}},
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
                    "severity": {"type": "string", "enum": list(AUDIT_SEVERITY_VALUES)},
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
                    "severity": {"type": "string", "enum": list(AUDIT_SEVERITY_VALUES)},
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

_TEST_SYSTEM_ITEM_SCHEMA = THREE_LAYER_SCHEMA["properties"]["test_systems"]["items"]
_MEASUREMENT_ITEM_SCHEMA = THREE_LAYER_SCHEMA["properties"]["measurements"]["items"]
_OBSERVATION_ITEM_SCHEMA = THREE_LAYER_SCHEMA["properties"]["observations"]["items"]
_FINDING_ITEM_SCHEMA = THREE_LAYER_SCHEMA["properties"]["findings"]["items"]
_LOCATOR_ITEM_SCHEMA = THREE_LAYER_SCHEMA["properties"]["locators"]["items"]
_EVIDENCE_PROFILE_SCHEMA = THREE_LAYER_SCHEMA["properties"]["study_units"]["items"]["properties"][
    "evidence_profile"
]
_SAMPLE_ITEM_PROPS = THREE_LAYER_SCHEMA["properties"]["study_units"]["items"]["properties"][
    "samples"
]["items"]["properties"]

CHART_EXTRACT_PATCH_SCHEMA: dict = {
    "type": "object",
    "additionalProperties": False,
    "required": ["measurements", "observations", "locators", "skipped_figures"],
    "properties": {
        "measurements": {
            "type": "array",
            "items": _MEASUREMENT_ITEM_SCHEMA,
        },
        "observations": {
            "type": "array",
            "items": _OBSERVATION_ITEM_SCHEMA,
        },
        "locators": {
            "type": "array",
            "minItems": 0,
            "items": _LOCATOR_ITEM_SCHEMA,
        },
        "skipped_figures": {
            "type": "array",
            "items": {"type": "string"},
        },
    },
}

INSIGHT_SYNTH_PATCH_SCHEMA: dict = {
    "type": "object",
    "additionalProperties": False,
    "required": ["study_unit_updates", "findings", "locators"],
    "properties": {
        "study_unit_updates": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["unit_id"],
                "properties": {
                    "unit_id": {"type": "string", "minLength": 1},
                    "evidence_profile": _EVIDENCE_PROFILE_SCHEMA,
                    "limit_text": {"type": "string"},
                    "confounders": {"type": "string"},
                    "missing_params": {"type": "array", "items": {"type": "string"}},
                },
            },
        },
        "findings": {
            "type": "array",
            "items": _FINDING_ITEM_SCHEMA,
        },
        "locators": {
            "type": "array",
            "minItems": 0,
            "items": _LOCATOR_ITEM_SCHEMA,
        },
    },
}

FAST_REPAIR_PATCH_SCHEMA: dict = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "upsert_locators",
        "sample_updates",
        "upsert_measurements",
        "remove_measurement_ids",
        "upsert_observations",
        "remove_observation_ids",
        "upsert_findings",
        "remove_finding_ids",
    ],
    "properties": {
        "upsert_locators": {
            "type": "array",
            "minItems": 0,
            "items": _LOCATOR_ITEM_SCHEMA,
        },
        "upsert_test_systems": {
            "type": "array",
            "items": _TEST_SYSTEM_ITEM_SCHEMA,
        },
        "study_unit_updates": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["unit_id"],
                "properties": {
                    "unit_id": {"type": "string", "minLength": 1},
                    "limit_text": {"type": "string"},
                    "confounders": {"type": "string"},
                    "missing_params": {"type": "array", "items": {"type": "string"}},
                },
            },
        },
        "sample_updates": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["unit_id", "sample_id"],
                "properties": {
                    "unit_id": {"type": "string", "minLength": 1},
                    "sample_id": {"type": "string", "minLength": 1},
                    "name": {"type": "string", "minLength": 1},
                    "role": {"type": "string"},
                    "composition": {"type": "string"},
                    "ingredients": _SAMPLE_ITEM_PROPS["ingredients"],
                    "process_params": _SAMPLE_ITEM_PROPS["process_params"],
                },
            },
        },
        "upsert_measurements": {
            "type": "array",
            "items": _MEASUREMENT_ITEM_SCHEMA,
        },
        "remove_measurement_ids": {
            "type": "array",
            "items": {"type": "string", "minLength": 1},
        },
        "upsert_observations": {
            "type": "array",
            "items": _OBSERVATION_ITEM_SCHEMA,
        },
        "remove_observation_ids": {
            "type": "array",
            "items": {"type": "string", "minLength": 1},
        },
        "upsert_findings": {
            "type": "array",
            "items": _FINDING_ITEM_SCHEMA,
        },
        "remove_finding_ids": {
            "type": "array",
            "items": {"type": "string", "minLength": 1},
        },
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

    test_system_ids: set[str] = set()
    test_systems = doc.get("test_systems")
    if test_systems is not None:
        if not isinstance(test_systems, list):
            errors.append("test_systems 必须是数组")
        else:
            for idx, ts in enumerate(test_systems):
                if not isinstance(ts, dict):
                    errors.append(f"test_systems[{idx}] 必须是对象")
                    continue
                extra_ts = set(ts.keys()) - _TEST_SYSTEM_KEYS
                if extra_ts:
                    errors.append(
                        f"test_systems[{idx}] 包含未知字段: {', '.join(sorted(extra_ts))}"
                    )
                ts_id = ts.get("system_id")
                if not isinstance(ts_id, str) or not ts_id.strip():
                    errors.append(f"test_systems[{idx}] 缺少有效的 system_id")
                elif ts_id in test_system_ids:
                    errors.append(f"test_systems.system_id 重复: {ts_id}")
                else:
                    test_system_ids.add(ts_id)
                if not isinstance(ts.get("name"), str) or not ts["name"].strip():
                    errors.append(f"test_systems[{idx}] 缺少有效的 name")
                st = ts.get("system_type")
                if not isinstance(st, str) or st not in TEST_SYSTEM_TYPES:
                    errors.append(f"test_systems[{idx}] system_type {st!r} 不在允许词表中")
                for str_key in (
                    "cathode",
                    "anode",
                    "electrolyte",
                    "test_conditions",
                    "missing_info",
                ):
                    if (
                        str_key in ts
                        and ts.get(str_key) is not None
                        and not isinstance(ts.get(str_key), str)
                    ):
                        errors.append(f"test_systems[{idx}].{str_key} 必须是字符串")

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
        if (
            "confounders" in unit
            and unit.get("confounders") is not None
            and not isinstance(unit.get("confounders"), str)
        ):
            errors.append(f"study_units[{idx}].confounders 必须是字符串")
        if "missing_params" in unit and unit.get("missing_params") is not None:
            mp = unit.get("missing_params")
            if not isinstance(mp, list) or not all(isinstance(x, str) for x in mp):
                errors.append(f"study_units[{idx}].missing_params 必须是字符串数组")
        if "evidence_profile" in unit and unit.get("evidence_profile") is not None:
            ep = unit.get("evidence_profile")
            if not isinstance(ep, dict):
                errors.append(f"study_units[{idx}].evidence_profile 必须是对象")
            else:
                extra_ep = set(ep.keys()) - _EVIDENCE_PROFILE_KEY_SET
                if extra_ep:
                    errors.append(
                        f"study_units[{idx}].evidence_profile 包含未知字段: {', '.join(sorted(extra_ep))}"
                    )
                for ep_k, ep_v in ep.items():
                    if ep_k in EVIDENCE_PROFILE_VALUES and ep_v is not None and ep_v != "":
                        if not isinstance(ep_v, str) or ep_v not in EVIDENCE_PROFILE_VALUES[ep_k]:
                            errors.append(
                                f"study_units[{idx}].evidence_profile.{ep_k} {ep_v!r} 不在允许词表中"
                            )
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
            if "modification_tags" in sample and sample.get("modification_tags") is not None:
                mtags = sample.get("modification_tags")
                if not isinstance(mtags, list) or not all(isinstance(x, str) for x in mtags):
                    errors.append(
                        f"study_units[{idx}].samples[{s_idx}].modification_tags 必须是字符串数组"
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
                        for str_key in ("role", "grade", "specs", "amount_text", "unit"):
                            if (
                                str_key in ing
                                and ing.get(str_key) is not None
                                and not isinstance(ing.get(str_key), str)
                            ):
                                errors.append(
                                    f"study_units[{idx}].samples[{s_idx}].ingredients[{ing_idx}].{str_key} 必须是字符串"
                                )
                        if "is_variable" in ing and not isinstance(ing.get("is_variable"), bool):
                            errors.append(
                                f"study_units[{idx}].samples[{s_idx}].ingredients[{ing_idx}].is_variable 必须是布尔值"
                            )
                        if "properties" in ing and ing.get("properties") is not None:
                            props = ing.get("properties")
                            if not isinstance(props, list):
                                errors.append(
                                    f"study_units[{idx}].samples[{s_idx}].ingredients[{ing_idx}].properties 必须是数组"
                                )
                            else:
                                for p_idx, prop_item in enumerate(props):
                                    if not isinstance(prop_item, dict):
                                        errors.append(
                                            f"study_units[{idx}].samples[{s_idx}].ingredients[{ing_idx}].properties[{p_idx}] 必须是对象"
                                        )
                                        continue
                                    extra_prop = set(prop_item.keys()) - _INGREDIENT_PROP_KEYS
                                    if extra_prop:
                                        errors.append(
                                            f"study_units[{idx}].samples[{s_idx}].ingredients[{ing_idx}].properties[{p_idx}] 包含未知字段: {', '.join(sorted(extra_prop))}"
                                        )
                                    if (
                                        not isinstance(prop_item.get("prop"), str)
                                        or not prop_item["prop"].strip()
                                    ):
                                        errors.append(
                                            f"study_units[{idx}].samples[{s_idx}].ingredients[{ing_idx}].properties[{p_idx}] 缺少有效的 prop"
                                        )
                                    if (
                                        not isinstance(prop_item.get("value_text"), str)
                                        or not prop_item["value_text"].strip()
                                    ):
                                        errors.append(
                                            f"study_units[{idx}].samples[{s_idx}].ingredients[{ing_idx}].properties[{p_idx}] 缺少有效的 value_text"
                                        )
                                    if (
                                        "unit" in prop_item
                                        and prop_item.get("unit") is not None
                                        and not isinstance(prop_item.get("unit"), str)
                                    ):
                                        errors.append(
                                            f"study_units[{idx}].samples[{s_idx}].ingredients[{ing_idx}].properties[{p_idx}].unit 必须是字符串"
                                        )
                                    if (
                                        "value_num" in prop_item
                                        and prop_item.get("value_num") is not None
                                    ):
                                        vnum = prop_item.get("value_num")
                                        if (
                                            not isinstance(vnum, (int, float))
                                            or isinstance(vnum, bool)
                                            or not math.isfinite(vnum)
                                        ):
                                            errors.append(
                                                f"study_units[{idx}].samples[{s_idx}].ingredients[{ing_idx}].properties[{p_idx}].value_num 必须是有限数值或 null"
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
            not isinstance(fig, dict)
            or not isinstance(fig.get("locator_id"), str)
            or fig.get("locator_id") not in locator_ids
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
        if not isinstance(uid, str) or uid not in unit_samples:
            errors.append(f"measurements[{idx}] unit_id {uid!r} 未指向有效的 L1 study_unit")
        elif (
            not isinstance(meas.get("sample_id"), str)
            or meas.get("sample_id") not in unit_samples[uid]
        ):
            errors.append(f"measurements[{idx}] sample_id {meas.get('sample_id')!r} 不属于 {uid}")
        for req in ("metric", "value_text"):
            if not isinstance(meas.get(req), str) or not meas[req].strip():
                errors.append(f"measurements[{idx}] 缺少 {req}")
        if "value_num" in meas and meas.get("value_num") is not None:
            vnum = meas.get("value_num")
            if (
                not isinstance(vnum, (int, float))
                or isinstance(vnum, bool)
                or not math.isfinite(vnum)
            ):
                errors.append(f"measurements[{idx}].value_num 必须是有限数值或 null")
        if "is_approx" in meas and meas.get("is_approx") is not None:
            if not isinstance(meas.get("is_approx"), bool):
                errors.append(f"measurements[{idx}].is_approx 必须是布尔值")
        for str_key in ("uncertainty", "replicates"):
            if (
                str_key in meas
                and meas.get(str_key) is not None
                and not isinstance(meas.get(str_key), str)
            ):
                errors.append(f"measurements[{idx}].{str_key} 必须是字符串")
        if "data_origin" in meas and meas.get("data_origin") is not None:
            origin = meas.get("data_origin")
            if not isinstance(origin, str) or origin not in DATA_ORIGIN_VALUES:
                errors.append(f"measurements[{idx}] data_origin {origin!r} 不在允许词表中")
        if "measurement_object" in meas and meas.get("measurement_object") is not None:
            m_obj = meas.get("measurement_object")
            if not isinstance(m_obj, str) or m_obj not in MEASUREMENT_OBJECT_VALUES:
                errors.append(f"measurements[{idx}] measurement_object {m_obj!r} 不在允许词表中")
        if "measurement_basis" in meas and meas.get("measurement_basis") is not None:
            if not isinstance(meas.get("measurement_basis"), str):
                errors.append(f"measurements[{idx}].measurement_basis 必须是字符串")
        if "test_system_id" in meas and meas.get("test_system_id") is not None:
            ts_id = meas.get("test_system_id")
            if not isinstance(ts_id, str):
                errors.append(f"measurements[{idx}].test_system_id 必须是字符串")
            elif ts_id.strip() and ts_id not in test_system_ids:
                errors.append(
                    f"measurements[{idx}] test_system_id {ts_id!r} 未指向已声明的 test_systems[].system_id"
                )
        if "metric_direction" in meas and meas.get("metric_direction") is not None:
            m_dir = meas.get("metric_direction")
            if not isinstance(m_dir, str) or m_dir not in METRIC_DIRECTION_VALUES:
                errors.append(f"measurements[{idx}] metric_direction {m_dir!r} 不在允许词表中")
        lids = meas.get("locator_ids")
        if not isinstance(lids, list) or not lids:
            errors.append(f"measurements[{idx}] locator_ids 至少需要 1 个有效 L3 定位")
        else:
            for lid in lids:
                if not isinstance(lid, str) or lid not in locator_ids:
                    errors.append(f"measurements[{idx}] locator_id {lid!r} 未指向有效的 L3 locator")

    observation_ids: set[str] = set()
    observations = doc.get("observations")
    if observations is not None:
        if not isinstance(observations, list):
            errors.append("observations 必须是数组")
        else:
            for idx, obs in enumerate(observations):
                if not isinstance(obs, dict):
                    errors.append(f"observations[{idx}] 必须是对象")
                    continue
                extra_obs = set(obs.keys()) - _OBSERVATION_KEYS
                if extra_obs:
                    errors.append(
                        f"observations[{idx}] 包含未知字段: {', '.join(sorted(extra_obs))}"
                    )
                oid = obs.get("observation_id")
                if not isinstance(oid, str) or not oid.strip():
                    errors.append(f"observations[{idx}] 缺少 observation_id")
                elif oid in observation_ids:
                    errors.append(f"observation_id 重复: {oid}")
                else:
                    observation_ids.add(oid)
                uid = obs.get("unit_id")
                if not isinstance(uid, str) or uid not in unit_samples:
                    errors.append(f"observations[{idx}] unit_id {uid!r} 未指向有效的 L1 study_unit")
                sids = obs.get("sample_ids")
                if not isinstance(sids, list):
                    errors.append(f"observations[{idx}].sample_ids 必须是数组")
                elif isinstance(uid, str) and uid in unit_samples:
                    for sid in sids:
                        if not isinstance(sid, str) or sid not in unit_samples[uid]:
                            errors.append(f"observations[{idx}] sample_id {sid!r} 不属于 {uid}")
                for req in ("method", "summary"):
                    if not isinstance(obs.get(req), str) or not obs[req].strip():
                        errors.append(f"observations[{idx}] 缺少 {req}")
                if "observation_object" in obs and obs.get("observation_object") is not None:
                    o_obj = obs.get("observation_object")
                    if not isinstance(o_obj, str) or o_obj not in MEASUREMENT_OBJECT_VALUES:
                        errors.append(
                            f"observations[{idx}] observation_object {o_obj!r} 不在允许词表中"
                        )
                if "conditions" in obs and obs.get("conditions") is not None:
                    if not isinstance(obs.get("conditions"), str):
                        errors.append(f"observations[{idx}].conditions 必须是字符串")
                if "test_system_id" in obs and obs.get("test_system_id") is not None:
                    ts_id = obs.get("test_system_id")
                    if not isinstance(ts_id, str):
                        errors.append(f"observations[{idx}].test_system_id 必须是字符串")
                    elif ts_id.strip() and ts_id not in test_system_ids:
                        errors.append(
                            f"observations[{idx}] test_system_id {ts_id!r} 未指向已声明的 test_systems[].system_id"
                        )
                lids = obs.get("locator_ids")
                if not isinstance(lids, list) or not lids:
                    errors.append(f"observations[{idx}] locator_ids 至少需要 1 个有效 L3 定位")
                else:
                    for lid in lids:
                        if not isinstance(lid, str) or lid not in locator_ids:
                            errors.append(
                                f"observations[{idx}] locator_id {lid!r} 未指向有效的 L3 locator"
                            )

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
        if not isinstance(uid, str) or uid not in unit_samples:
            errors.append(f"findings[{idx}] unit_id {uid!r} 未指向有效的 L1 study_unit")
        if fnd.get("relation_to_l1") not in RELATION_LABELS:
            errors.append(f"findings[{idx}] relation_to_l1 无效")
        if fnd.get("assessment") not in ASSESSMENT_VALUES:
            errors.append(f"findings[{idx}] assessment {fnd.get('assessment')!r} 不在允许词表中")
        if "evidence_basis" in fnd and fnd.get("evidence_basis") is not None:
            eb = fnd.get("evidence_basis")
            if not isinstance(eb, str) or eb not in EVIDENCE_BASIS_VALUES:
                errors.append(f"findings[{idx}] evidence_basis {eb!r} 不在允许词表中")
        if "claim_type" in fnd and fnd.get("claim_type") is not None:
            ct = fnd.get("claim_type")
            if not isinstance(ct, str) or ct not in CLAIM_TYPE_VALUES:
                errors.append(f"findings[{idx}] claim_type {ct!r} 不在允许词表中")
        for str_key in ("applicable_scope", "confounder_note"):
            if (
                str_key in fnd
                and fnd.get(str_key) is not None
                and not isinstance(fnd.get(str_key), str)
            ):
                errors.append(f"findings[{idx}].{str_key} 必须是字符串")
        if not isinstance(fnd.get("statement"), str) or not fnd["statement"].strip():
            errors.append(f"findings[{idx}] 缺少 statement")
        if "evidence_quality" in fnd and fnd.get("evidence_quality") is not None:
            eq = fnd.get("evidence_quality")
            if not isinstance(eq, dict):
                errors.append(f"findings[{idx}].evidence_quality 必须是对象")
            else:
                extra_eq = set(eq.keys()) - _EVIDENCE_QUALITY_KEY_SET
                if extra_eq:
                    errors.append(
                        f"findings[{idx}].evidence_quality 包含未知字段: {', '.join(sorted(extra_eq))}"
                    )
                for eq_k, eq_v in eq.items():
                    if eq_k in _EVIDENCE_QUALITY_KEY_SET and not isinstance(eq_v, str):
                        errors.append(f"findings[{idx}].evidence_quality.{eq_k} 必须是字符串")
        mids = fnd.get("measurement_ids")
        if not isinstance(mids, list):
            errors.append(f"findings[{idx}].measurement_ids 必须是数组")
        else:
            for mid in mids:
                if not isinstance(mid, str) or mid not in measurement_ids:
                    errors.append(f"findings[{idx}] measurement_id {mid!r} 不存在")
        if "observation_ids" in fnd and fnd.get("observation_ids") is not None:
            oids = fnd.get("observation_ids")
            if not isinstance(oids, list):
                errors.append(f"findings[{idx}].observation_ids 必须是数组")
            else:
                for oid in oids:
                    if not isinstance(oid, str) or oid not in observation_ids:
                        errors.append(f"findings[{idx}] observation_id {oid!r} 不存在")
        lids = fnd.get("locator_ids")
        if not isinstance(lids, list) or not lids:
            errors.append(f"findings[{idx}] locator_ids 至少需要 1 个有效 L3 定位")
        else:
            for lid in lids:
                if not isinstance(lid, str) or lid not in locator_ids:
                    errors.append(f"findings[{idx}] locator_id {lid!r} 未指向有效的 L3 locator")
    return errors


_ELECTROCHEM_METRICS_RE = re.compile(
    r"(capacity|coulombic|rate_capacity|容量保持|比容量|库仑效率|倍率|电化学窗口|循环)",
    re.IGNORECASE,
)


def diagnose_step_a_quality(doc: object, *, material_type: str = "") -> dict:
    """Step A quality diagnostics reporting coverage, semantic warnings, and blocking contradictions."""
    if not isinstance(doc, dict):
        return {
            "ok": False,
            "warnings": ["文档不是 JSON 对象"],
            "blocking": ["文档不是 JSON 对象"],
            "stats": {},
        }

    test_systems = doc.get("test_systems") if isinstance(doc.get("test_systems"), list) else []
    units = doc.get("study_units") if isinstance(doc.get("study_units"), list) else []
    measurements = doc.get("measurements") if isinstance(doc.get("measurements"), list) else []
    observations = doc.get("observations") if isinstance(doc.get("observations"), list) else []
    findings = doc.get("findings") if isinstance(doc.get("findings"), list) else []

    samples_count = 0
    ingredient_properties_count = 0
    sample_by_id: dict[str, dict] = {}
    for u in units:
        if not isinstance(u, dict) or not isinstance(u.get("samples"), list):
            continue
        for s in u["samples"]:
            if not isinstance(s, dict):
                continue
            sid = str(s.get("sample_id") or "").strip()
            if sid:
                if sid in sample_by_id:
                    continue
                sample_by_id[sid] = s
            samples_count += 1
            if not isinstance(s.get("ingredients"), list):
                continue
            for ing in s["ingredients"]:
                if isinstance(ing, dict) and isinstance(ing.get("properties"), list):
                    ingredient_properties_count += sum(
                        1 for p in ing["properties"] if isinstance(p, dict)
                    )

    m_obj_cnt = 0
    m_basis_cnt = 0
    m_dir_cnt = 0
    m_ts_cnt = 0
    m_num_cnt = 0
    f_claim_cnt = 0
    f_eq_cnt = 0
    speculation_overrated_count = 0
    warnings: list[str] = []
    blocking: list[str] = []
    sample_meas_objects: dict[str, set[str]] = {}

    for idx, meas in enumerate(measurements):
        if not isinstance(meas, dict):
            continue
        mid = str(meas.get("measurement_id") or f"measurements[{idx}]")
        m_sid = str(meas.get("sample_id") or "").strip()
        metric = str(meas.get("metric") or "").strip()
        metric_zh = humanize_metric(metric)
        unit_clean = re.sub(r"\s+", "", str(meas.get("unit") or "")).replace("µ", "μ")
        m_obj = str(meas.get("measurement_object") or "").strip()
        m_basis = str(meas.get("measurement_basis") or "").strip()
        m_dir = str(meas.get("metric_direction") or "").strip()
        ts_id = str(meas.get("test_system_id") or "").strip()
        vnum = meas.get("value_num")

        if m_obj in MEASUREMENT_OBJECT_VALUES:
            m_obj_cnt += 1
            if m_sid:
                sample_meas_objects.setdefault(m_sid, set()).add(m_obj)
        if m_basis:
            m_basis_cnt += 1
        if m_dir in METRIC_DIRECTION_VALUES:
            m_dir_cnt += 1
        if ts_id:
            m_ts_cnt += 1
        if isinstance(vnum, (int, float)) and not isinstance(vnum, bool):
            m_num_cnt += 1

        if (metric_zh == "离子电导率" or metric.lower() == "ionic_conductivity") and unit_clean in (
            "S",
            "mS",
            "μS",
        ):
            msg = f"{mid} ({metric_zh}) 量纲矛盾：单位 {unit_clean} 为纯电导单位，缺少长度维度（如 mS/cm 或 S/cm）"
            blocking.append(msg)
            warnings.append(msg)

        if ("热收缩" in metric_zh or "shrinkage" in metric.lower()) and not m_basis:
            warnings.append(
                f"{mid} ({metric_zh}) 缺少 measurement_basis（如 MD/TD/area_based 及保温时长）"
            )
        if (
            "孔隙率" in metric_zh
            or "porosity" in metric.lower()
            or "厚度" in metric_zh
            or "thickness" in metric.lower()
        ) and not m_obj:
            warnings.append(
                f"{mid} ({metric_zh}) 缺少 measurement_object（需区分基膜/涂层/复合隔膜）"
            )
        if _ELECTROCHEM_METRICS_RE.search(f"{metric} {metric_zh}") and not ts_id:
            warnings.append(f"{mid} ({metric_zh}) 缺少 test_system_id 绑定")

    for idx, obs in enumerate(observations):
        if not isinstance(obs, dict):
            continue
        obs_obj = str(obs.get("observation_object") or "").strip()
        oid = str(obs.get("observation_id") or f"observations[{idx}]")
        sids = obs.get("sample_ids") if isinstance(obs.get("sample_ids"), list) else []
        if obs_obj in ("coating_layer", "composite_separator"):
            for sid in sids:
                sid_clean = str(sid or "").strip()
                if not sid_clean:
                    continue
                if sample_meas_objects.get(sid_clean) == {"substrate"}:
                    sample_info = sample_by_id.get(sid_clean) or {}
                    sname = sample_info.get("name") or sid_clean
                    warnings.append(
                        f"{oid} observation_object 为 {obs_obj}，但 sample_ids 包含在 measurements "
                        f"中仅标注 substrate 的样品 {sid_clean} ({sname})，疑似对象混用"
                    )
        if obs_obj != "coating_layer":
            continue
        for sid in sids:
            sample = sample_by_id.get(str(sid or "").strip())
            if not sample:
                continue
            role = str(sample.get("role") or "").strip().lower()
            name = str(sample.get("name") or "").strip().lower()
            is_control_role = any(kw in role for kw in ("对照", "空白", "control", "blank"))
            is_bare_name = any(
                kw in name for kw in ("pristine", "bare", "裸", "未涂", "原膜", "空白")
            )
            ings = sample.get("ingredients") if isinstance(sample.get("ingredients"), list) else []
            has_coating_ing = any(
                isinstance(ing, dict)
                and any(
                    ck in str(ing.get("role") or "").lower()
                    for ck in ("填料", "粘结剂", "涂层", "filler", "binder", "coating")
                )
                for ing in ings
            )
            if is_control_role and is_bare_name and not has_coating_ing:
                msg = (
                    f"{oid} observation_object 为 coating_layer，但 sample_ids 包含裸基膜对照样品 "
                    f"{sid} ({sample.get('name')})"
                )
                blocking.append(msg)
                warnings.append(msg)

    for idx, fnd in enumerate(findings):
        if not isinstance(fnd, dict):
            continue
        fid = str(fnd.get("finding_id") or f"findings[{idx}]")
        ct = str(fnd.get("claim_type") or "").strip()
        eb = str(fnd.get("evidence_basis") or "").strip()
        assess = str(fnd.get("assessment") or "").strip()
        eq = fnd.get("evidence_quality")
        mids = fnd.get("measurement_ids") if isinstance(fnd.get("measurement_ids"), list) else []
        oids = fnd.get("observation_ids") if isinstance(fnd.get("observation_ids"), list) else []

        if ct in CLAIM_TYPE_VALUES:
            f_claim_cnt += 1
        if isinstance(eq, dict) and any(
            isinstance(eq.get(k), str) and eq.get(k).strip() for k in EVIDENCE_QUALITY_KEYS
        ):
            f_eq_cnt += 1
        if eb == "experimental" and not mids and not oids:
            msg = f"{fid} 标注为 experimental 但未绑定任何 measurement_ids 或 observation_ids"
            blocking.append(msg)
            warnings.append(msg)
        if ct == "author_speculation" and assess in ("supported", "supported_limited"):
            speculation_overrated_count += 1
            msg = f"{fid} claim_type 为 author_speculation，不应标注为 {assess}"
            blocking.append(msg)
            warnings.append(msg)

    return {
        "ok": len(warnings) == 0 and len(blocking) == 0,
        "warnings": warnings,
        "blocking": blocking,
        "stats": {
            "test_systems_count": len(test_systems),
            "study_units_count": len(units),
            "samples_count": samples_count,
            "measurements_count": len(measurements),
            "observations_count": len(observations),
            "findings_count": len(findings),
            "measurements_with_object": m_obj_cnt,
            "measurements_with_basis": m_basis_cnt,
            "measurements_with_direction": m_dir_cnt,
            "measurements_with_test_system": m_ts_cnt,
            "findings_with_claim_type": f_claim_cnt,
            "ingredient_properties_count": ingredient_properties_count,
            "numeric_value_coverage": round(m_num_cnt / len(measurements), 4)
            if measurements
            else 0.0,
            "evidence_quality_coverage": round(f_eq_cnt / len(findings), 4) if findings else 0.0,
            "speculation_overrated_count": speculation_overrated_count,
        },
    }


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
        items = doc.get(key)
        if not isinstance(items, list):
            errors.append(f"{key} 必须是数组")
            continue
        for idx, item in enumerate(items):
            if not isinstance(item, dict):
                errors.append(f"{key}[{idx}] 必须是对象")
                continue
            sev = item.get("severity")
            if sev is not None and sev != "":
                if not isinstance(sev, str) or sev not in AUDIT_SEVERITY_VALUES:
                    errors.append(f"{key}[{idx}].severity {sev!r} 不在允许词表中")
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


def _alloc_patch_id(orig: str, prefix: str, used: set[str]) -> str:
    """Return orig if unused, otherwise a deterministic non-colliding prefixed ID."""
    clean = orig.strip()
    if clean and clean not in used:
        used.add(clean)
        return clean
    if clean:
        candidate = f"{prefix}{clean}"
        if candidate not in used:
            used.add(candidate)
            return candidate
    n = 1
    while f"{prefix}{n}" in used:
        n += 1
    candidate = f"{prefix}{n}"
    used.add(candidate)
    return candidate


def _validate_patch_locators(locators: object, prefix: str) -> list[str]:
    errors: list[str] = []
    if not isinstance(locators, list):
        return [f"{prefix}.locators 必须是数组"]
    seen: set[str] = set()
    for idx, loc in enumerate(locators):
        if not isinstance(loc, dict):
            errors.append(f"{prefix}.locators[{idx}] 必须是对象")
            continue
        lid = loc.get("locator_id")
        if not isinstance(lid, str) or not lid.strip():
            errors.append(f"{prefix}.locators[{idx}] 缺少 locator_id")
        elif lid in seen:
            errors.append(f"{prefix}.locators locator_id 重复: {lid}")
        else:
            seen.add(lid)
        page = loc.get("page")
        if type(page) is not int or page < 1:
            errors.append(f"{prefix}.locators[{idx}] page 须为正整数")
        if not isinstance(loc.get("quote"), str) or not loc["quote"].strip():
            errors.append(f"{prefix}.locators[{idx}] 缺少 quote")
        if loc.get("evidence_role") not in EVIDENCE_ROLES:
            errors.append(f"{prefix}.locators[{idx}] evidence_role 无效")
    return errors


def _merge_patch_locators(
    doc: dict,
    patch_locators: object,
    *,
    prefix: str,
    existing_locator_ids: set[str],
) -> dict[str, str]:
    """Append valid locators from patch into doc, returning orig->new ID remap."""
    locator_remap: dict[str, str] = {}
    if not isinstance(patch_locators, list):
        return locator_remap
    if not isinstance(doc.get("locators"), list):
        doc["locators"] = []
    doc_locators = doc["locators"]
    for loc in patch_locators:
        if not isinstance(loc, dict):
            continue
        orig_lid = loc.get("locator_id")
        page = loc.get("page")
        quote = loc.get("quote")
        role = loc.get("evidence_role")
        if (
            not isinstance(orig_lid, str)
            or not orig_lid.strip()
            or type(page) is not int
            or page < 1
            or not isinstance(quote, str)
            or not quote.strip()
            or role not in EVIDENCE_ROLES
        ):
            continue
        new_lid = _alloc_patch_id(orig_lid, prefix, existing_locator_ids)
        locator_remap[orig_lid] = new_lid
        copied = copy.deepcopy(loc)
        copied["locator_id"] = new_lid
        doc_locators.append(copied)
    return locator_remap


def _remap_valid_lids(
    raw_lids: object, locator_remap: dict[str, str], existing_locator_ids: set[str]
) -> list[str]:
    if not isinstance(raw_lids, list):
        return []
    out: list[str] = []
    for lid in raw_lids:
        if not isinstance(lid, str):
            continue
        mapped = locator_remap.get(lid, lid)
        if mapped in existing_locator_ids and mapped not in out:
            out.append(mapped)
    return out


def validate_chart_patch(patch: object) -> list[str]:
    """Validate CHART_EXTRACT_PATCH_SCHEMA structure."""
    if not isinstance(patch, dict):
        return ["图表补丁必须是 JSON 对象"]
    errors: list[str] = []
    for key in ("measurements", "observations", "locators", "skipped_figures"):
        if key not in patch:
            errors.append(f"图表补丁缺少必填字段 {key}")
    if "measurements" in patch:
        meas = patch.get("measurements")
        if not isinstance(meas, list):
            errors.append("图表补丁 measurements 必须是数组")
        else:
            for idx, m in enumerate(meas):
                if not isinstance(m, dict):
                    errors.append(f"图表补丁 measurements[{idx}] 必须是对象")
                    continue
                for req in ("measurement_id", "unit_id", "sample_id", "metric", "value_text"):
                    if not isinstance(m.get(req), str) or not m[req].strip():
                        errors.append(f"图表补丁 measurements[{idx}] 缺少 {req}")
    if "observations" in patch:
        obs = patch.get("observations")
        if not isinstance(obs, list):
            errors.append("图表补丁 observations 必须是数组")
        else:
            for idx, o in enumerate(obs):
                if not isinstance(o, dict):
                    errors.append(f"图表补丁 observations[{idx}] 必须是对象")
                    continue
                for req in ("observation_id", "unit_id", "method", "summary"):
                    if not isinstance(o.get(req), str) or not o[req].strip():
                        errors.append(f"图表补丁 observations[{idx}] 缺少 {req}")
    if "locators" in patch:
        errors.extend(_validate_patch_locators(patch.get("locators"), "图表补丁"))
    if "skipped_figures" in patch:
        sf = patch.get("skipped_figures")
        if not isinstance(sf, list) or not all(isinstance(x, str) for x in sf):
            errors.append("图表补丁 skipped_figures 必须是字符串数组")
    return errors


def _meas_dedup_key(m: dict) -> tuple[str, str, str, str, str]:
    return (
        str(m.get("sample_id") or "").strip(),
        humanize_metric(str(m.get("metric") or "")).strip(),
        str(m.get("value_text") or "").strip(),
        str(m.get("unit") or "").strip(),
        str(m.get("conditions") or "").strip(),
    )


def merge_chart_patch(base_doc: dict, patch: dict) -> dict:
    """Losslessly merge a chart-extract patch into base_doc without mutating inputs."""
    doc = copy.deepcopy(base_doc)
    if not isinstance(patch, dict):
        return doc

    unit_samples: dict[str, set[str]] = {}
    for u in doc.get("study_units") or []:
        if not isinstance(u, dict) or not u.get("unit_id"):
            continue
        unit_samples[u["unit_id"]] = {
            s["sample_id"]
            for s in (u.get("samples") or [])
            if isinstance(s, dict) and isinstance(s.get("sample_id"), str) and s["sample_id"]
        }

    test_system_ids = {
        ts["system_id"]
        for ts in (doc.get("test_systems") or [])
        if isinstance(ts, dict) and isinstance(ts.get("system_id"), str) and ts["system_id"]
    }
    existing_locator_ids = {
        loc["locator_id"]
        for loc in (doc.get("locators") or [])
        if isinstance(loc, dict) and isinstance(loc.get("locator_id"), str)
    }
    existing_measurement_ids = {
        m["measurement_id"]
        for m in (doc.get("measurements") or [])
        if isinstance(m, dict) and isinstance(m.get("measurement_id"), str)
    }
    existing_observation_ids = {
        o["observation_id"]
        for o in (doc.get("observations") or [])
        if isinstance(o, dict) and isinstance(o.get("observation_id"), str)
    }

    locator_remap = _merge_patch_locators(
        doc, patch.get("locators"), prefix="L_chart_", existing_locator_ids=existing_locator_ids
    )

    if not isinstance(doc.get("measurements"), list):
        doc["measurements"] = []
    doc_meas = doc["measurements"]
    existing_meas_keys = {_meas_dedup_key(m) for m in doc_meas if isinstance(m, dict)}

    for raw_m in patch.get("measurements") or []:
        if not isinstance(raw_m, dict):
            continue
        uid = raw_m.get("unit_id")
        sid = raw_m.get("sample_id")
        if not isinstance(uid, str) or uid not in unit_samples:
            continue
        if not isinstance(sid, str) or sid not in unit_samples[uid]:
            continue
        if not isinstance(raw_m.get("metric"), str) or not raw_m["metric"].strip():
            continue
        if not isinstance(raw_m.get("value_text"), str) or not raw_m["value_text"].strip():
            continue
        valid_lids = _remap_valid_lids(
            raw_m.get("locator_ids"), locator_remap, existing_locator_ids
        )
        if not valid_lids:
            continue
        key = _meas_dedup_key(raw_m)
        if key in existing_meas_keys:
            continue

        m = copy.deepcopy(raw_m)
        m["measurement_id"] = _alloc_patch_id(
            str(m.get("measurement_id") or ""), "M_chart_", existing_measurement_ids
        )
        m["locator_ids"] = valid_lids
        if not m.get("data_origin") or m.get("data_origin") not in DATA_ORIGIN_VALUES:
            m["data_origin"] = "plot_estimated"
        if "measurement_object" in m and m["measurement_object"] not in MEASUREMENT_OBJECT_VALUES:
            m.pop("measurement_object", None)
        if "metric_direction" in m and m["metric_direction"] not in METRIC_DIRECTION_VALUES:
            m.pop("metric_direction", None)
        ts_id = m.get("test_system_id")
        if ts_id is not None and (
            not isinstance(ts_id, str) or (ts_id.strip() and ts_id not in test_system_ids)
        ):
            m.pop("test_system_id", None)
        doc_meas.append(m)
        existing_meas_keys.add(key)

    if not isinstance(doc.get("observations"), list):
        doc["observations"] = []
    doc_obs = doc["observations"]
    for raw_o in patch.get("observations") or []:
        if not isinstance(raw_o, dict):
            continue
        uid = raw_o.get("unit_id")
        if not isinstance(uid, str) or uid not in unit_samples:
            continue
        if not isinstance(raw_o.get("method"), str) or not raw_o["method"].strip():
            continue
        if not isinstance(raw_o.get("summary"), str) or not raw_o["summary"].strip():
            continue
        valid_lids = _remap_valid_lids(
            raw_o.get("locator_ids"), locator_remap, existing_locator_ids
        )
        if not valid_lids:
            continue

        obs = {k: copy.deepcopy(v) for k, v in raw_o.items() if k in _OBSERVATION_KEYS}
        obs["observation_id"] = _alloc_patch_id(
            str(obs.get("observation_id") or ""), "O_chart_", existing_observation_ids
        )
        obs["sample_ids"] = [
            s
            for s in (obs.get("sample_ids") or [])
            if isinstance(s, str) and s in unit_samples[uid]
        ]
        obs["locator_ids"] = valid_lids
        if (
            "observation_object" in obs
            and obs["observation_object"] not in MEASUREMENT_OBJECT_VALUES
        ):
            obs.pop("observation_object", None)
        ts_id = obs.get("test_system_id")
        if ts_id is not None and (
            not isinstance(ts_id, str) or (ts_id.strip() and ts_id not in test_system_ids)
        ):
            obs.pop("test_system_id", None)
        doc_obs.append(obs)

    skipped = [
        str(s).strip()
        for s in (patch.get("skipped_figures") or [])
        if isinstance(s, str) and s.strip()
    ]
    if skipped and isinstance(doc.get("study_units"), list) and doc["study_units"]:
        first_unit = doc["study_units"][0]
        if isinstance(first_unit, dict):
            note = "未读图表说明：" + "；".join(skipped)
            prev_limit = str(first_unit.get("limit_text") or "").strip()
            if not prev_limit:
                first_unit["limit_text"] = note
            elif note not in prev_limit:
                first_unit["limit_text"] = f"{prev_limit}；{note}"

    return doc


def validate_insight_patch(patch: object) -> list[str]:
    """Validate INSIGHT_SYNTH_PATCH_SCHEMA structure."""
    if not isinstance(patch, dict):
        return ["洞察补丁必须是 JSON 对象"]
    errors: list[str] = []
    for key in ("study_unit_updates", "findings", "locators"):
        if key not in patch:
            errors.append(f"洞察补丁缺少必填字段 {key}")
    if "study_unit_updates" in patch:
        updates = patch.get("study_unit_updates")
        if not isinstance(updates, list):
            errors.append("洞察补丁 study_unit_updates 必须是数组")
        else:
            for idx, upd in enumerate(updates):
                if not isinstance(upd, dict):
                    errors.append(f"洞察补丁 study_unit_updates[{idx}] 必须是对象")
                    continue
                if not isinstance(upd.get("unit_id"), str) or not upd["unit_id"].strip():
                    errors.append(f"洞察补丁 study_unit_updates[{idx}] 缺少 unit_id")
                ep = upd.get("evidence_profile")
                if ep is not None:
                    if not isinstance(ep, dict):
                        errors.append(
                            f"洞察补丁 study_unit_updates[{idx}].evidence_profile 必须是对象"
                        )
                    else:
                        for ep_k, ep_v in ep.items():
                            if (
                                ep_k in EVIDENCE_PROFILE_VALUES
                                and ep_v is not None
                                and ep_v != ""
                                and ep_v not in EVIDENCE_PROFILE_VALUES[ep_k]
                            ):
                                errors.append(
                                    f"洞察补丁 study_unit_updates[{idx}].evidence_profile.{ep_k} 无效"
                                )
    if "findings" in patch:
        findings = patch.get("findings")
        if not isinstance(findings, list):
            errors.append("洞察补丁 findings 必须是数组")
        else:
            for idx, fnd in enumerate(findings):
                if not isinstance(fnd, dict):
                    errors.append(f"洞察补丁 findings[{idx}] 必须是对象")
                    continue
                for req in ("finding_id", "unit_id", "statement"):
                    if not isinstance(fnd.get(req), str) or not fnd[req].strip():
                        errors.append(f"洞察补丁 findings[{idx}] 缺少 {req}")
                if fnd.get("relation_to_l1") not in RELATION_LABELS:
                    errors.append(f"洞察补丁 findings[{idx}] relation_to_l1 无效")
                if fnd.get("assessment") not in ASSESSMENT_VALUES:
                    errors.append(f"洞察补丁 findings[{idx}] assessment 无效")
    if "locators" in patch:
        errors.extend(_validate_patch_locators(patch.get("locators"), "洞察补丁"))
    return errors


def merge_insight_patch(base_doc: dict, patch: dict) -> dict:
    """Safely merge study_unit_updates and curated findings into base_doc without mutating inputs."""
    doc = copy.deepcopy(base_doc)
    if not isinstance(patch, dict):
        return doc

    existing_locator_ids = {
        loc["locator_id"]
        for loc in (doc.get("locators") or [])
        if isinstance(loc, dict) and isinstance(loc.get("locator_id"), str)
    }
    locator_remap = _merge_patch_locators(
        doc, patch.get("locators"), prefix="L_synth_", existing_locator_ids=existing_locator_ids
    )

    unit_by_id = {
        u["unit_id"]: u
        for u in (doc.get("study_units") or [])
        if isinstance(u, dict) and isinstance(u.get("unit_id"), str) and u["unit_id"]
    }
    for upd in patch.get("study_unit_updates") or []:
        if not isinstance(upd, dict):
            continue
        uid = upd.get("unit_id")
        if not isinstance(uid, str) or uid not in unit_by_id:
            continue
        unit = unit_by_id[uid]
        ep = upd.get("evidence_profile")
        if isinstance(ep, dict):
            cleaned_ep = {
                k: v
                for k, v in ep.items()
                if k in _EVIDENCE_PROFILE_KEY_SET
                and isinstance(v, str)
                and v in EVIDENCE_PROFILE_VALUES[k]
            }
            if cleaned_ep:
                unit["evidence_profile"] = {
                    **(unit.get("evidence_profile") or {}),
                    **cleaned_ep,
                }
        limit_text = upd.get("limit_text")
        if isinstance(limit_text, str) and limit_text.strip():
            unit["limit_text"] = limit_text.strip()
        confounders = upd.get("confounders")
        if isinstance(confounders, str) and confounders.strip():
            unit["confounders"] = confounders.strip()
        mp = upd.get("missing_params")
        if isinstance(mp, list):
            cleaned_mp = [x.strip() for x in mp if isinstance(x, str) and x.strip()]
            if cleaned_mp:
                unit["missing_params"] = cleaned_mp

    existing_measurement_ids = {
        m["measurement_id"]
        for m in (doc.get("measurements") or [])
        if isinstance(m, dict) and isinstance(m.get("measurement_id"), str)
    }
    existing_observation_ids = {
        o["observation_id"]
        for o in (doc.get("observations") or [])
        if isinstance(o, dict) and isinstance(o.get("observation_id"), str)
    }
    used_finding_ids = {
        f["finding_id"]
        for f in (doc.get("findings") or [])
        if isinstance(f, dict) and isinstance(f.get("finding_id"), str)
    }

    new_findings: list[dict] = []
    for raw_f in patch.get("findings") or []:
        if not isinstance(raw_f, dict):
            continue
        uid = raw_f.get("unit_id")
        if not isinstance(uid, str) or uid not in unit_by_id:
            continue
        if raw_f.get("relation_to_l1") not in RELATION_LABELS:
            continue
        if raw_f.get("assessment") not in ASSESSMENT_VALUES:
            continue
        if not isinstance(raw_f.get("statement"), str) or not raw_f["statement"].strip():
            continue
        valid_lids = _remap_valid_lids(
            raw_f.get("locator_ids"), locator_remap, existing_locator_ids
        )
        if not valid_lids:
            continue

        fnd = copy.deepcopy(raw_f)
        fnd["finding_id"] = _alloc_patch_id(
            str(fnd.get("finding_id") or ""), "F_synth_", used_finding_ids
        )
        fnd["locator_ids"] = valid_lids
        fnd["measurement_ids"] = [
            mid
            for mid in (fnd.get("measurement_ids") or [])
            if isinstance(mid, str) and mid in existing_measurement_ids
        ]
        if "observation_ids" in fnd:
            if isinstance(fnd.get("observation_ids"), list):
                fnd["observation_ids"] = [
                    oid
                    for oid in fnd["observation_ids"]
                    if isinstance(oid, str) and oid in existing_observation_ids
                ]
            else:
                fnd.pop("observation_ids", None)
        if "evidence_basis" in fnd and fnd["evidence_basis"] not in EVIDENCE_BASIS_VALUES:
            fnd.pop("evidence_basis", None)
        if "claim_type" in fnd and fnd["claim_type"] not in CLAIM_TYPE_VALUES:
            fnd.pop("claim_type", None)
        if "evidence_quality" in fnd:
            eq = fnd.get("evidence_quality")
            if isinstance(eq, dict):
                fnd["evidence_quality"] = {k: str(eq.get(k) or "") for k in EVIDENCE_QUALITY_KEYS}
            else:
                fnd.pop("evidence_quality", None)
        new_findings.append(fnd)

    if new_findings:
        doc["findings"] = new_findings

    return doc


def validate_fast_repair_patch(patch: object) -> list[str]:
    """Validate FAST_REPAIR_PATCH_SCHEMA structure."""
    if not isinstance(patch, dict):
        return ["定点修复补丁必须是 JSON 对象"]
    errors: list[str] = []
    required_lists = (
        "upsert_locators",
        "sample_updates",
        "upsert_measurements",
        "remove_measurement_ids",
        "upsert_observations",
        "remove_observation_ids",
        "upsert_findings",
        "remove_finding_ids",
    )
    for key in required_lists:
        if key not in patch:
            errors.append(f"定点修复补丁缺少必填字段 {key}")
        elif not isinstance(patch.get(key), list):
            errors.append(f"定点修复补丁 {key} 必须是数组")

    if isinstance(patch.get("upsert_locators"), list):
        errors.extend(_validate_patch_locators(patch.get("upsert_locators"), "定点修复补丁"))

    if "upsert_test_systems" in patch and patch.get("upsert_test_systems") is not None:
        if not isinstance(patch.get("upsert_test_systems"), list):
            errors.append("定点修复补丁 upsert_test_systems 必须是数组")
        else:
            for idx, ts in enumerate(patch["upsert_test_systems"]):
                if not isinstance(ts, dict):
                    errors.append(f"定点修复补丁 upsert_test_systems[{idx}] 必须是对象")
                    continue
                for req in ("system_id", "name"):
                    if not isinstance(ts.get(req), str) or not ts[req].strip():
                        errors.append(f"定点修复补丁 upsert_test_systems[{idx}] 缺少 {req}")
                if ts.get("system_type") not in TEST_SYSTEM_TYPES:
                    errors.append(f"定点修复补丁 upsert_test_systems[{idx}] system_type 无效")

    if "study_unit_updates" in patch and patch.get("study_unit_updates") is not None:
        if not isinstance(patch.get("study_unit_updates"), list):
            errors.append("定点修复补丁 study_unit_updates 必须是数组")
        else:
            for idx, upd in enumerate(patch["study_unit_updates"]):
                if not isinstance(upd, dict):
                    errors.append(f"定点修复补丁 study_unit_updates[{idx}] 必须是对象")
                    continue
                if not isinstance(upd.get("unit_id"), str) or not upd["unit_id"].strip():
                    errors.append(f"定点修复补丁 study_unit_updates[{idx}] 缺少 unit_id")
                for str_field in ("limit_text", "confounders"):
                    if (
                        str_field in upd
                        and upd.get(str_field) is not None
                        and not isinstance(upd.get(str_field), str)
                    ):
                        errors.append(
                            f"定点修复补丁 study_unit_updates[{idx}].{str_field} 必须是字符串"
                        )
                if "missing_params" in upd and upd.get("missing_params") is not None:
                    if not isinstance(upd.get("missing_params"), list) or not all(
                        isinstance(x, str) for x in upd["missing_params"]
                    ):
                        errors.append(
                            f"定点修复补丁 study_unit_updates[{idx}].missing_params 必须是字符串数组"
                        )

    if isinstance(patch.get("sample_updates"), list):
        for idx, upd in enumerate(patch["sample_updates"]):
            if not isinstance(upd, dict):
                errors.append(f"定点修复补丁 sample_updates[{idx}] 必须是对象")
                continue
            for req in ("unit_id", "sample_id"):
                if not isinstance(upd.get(req), str) or not upd[req].strip():
                    errors.append(f"定点修复补丁 sample_updates[{idx}] 缺少 {req}")

    if isinstance(patch.get("upsert_measurements"), list):
        for idx, m in enumerate(patch["upsert_measurements"]):
            if not isinstance(m, dict):
                errors.append(f"定点修复补丁 upsert_measurements[{idx}] 必须是对象")
                continue
            for req in ("measurement_id", "unit_id", "sample_id", "metric", "value_text"):
                if not isinstance(m.get(req), str) or not m[req].strip():
                    errors.append(f"定点修复补丁 upsert_measurements[{idx}] 缺少 {req}")

    if isinstance(patch.get("upsert_observations"), list):
        for idx, o in enumerate(patch["upsert_observations"]):
            if not isinstance(o, dict):
                errors.append(f"定点修复补丁 upsert_observations[{idx}] 必须是对象")
                continue
            for req in ("observation_id", "unit_id", "method", "summary"):
                if not isinstance(o.get(req), str) or not o[req].strip():
                    errors.append(f"定点修复补丁 upsert_observations[{idx}] 缺少 {req}")

    if isinstance(patch.get("upsert_findings"), list):
        for idx, fnd in enumerate(patch["upsert_findings"]):
            if not isinstance(fnd, dict):
                errors.append(f"定点修复补丁 upsert_findings[{idx}] 必须是对象")
                continue
            for req in ("finding_id", "unit_id", "statement"):
                if not isinstance(fnd.get(req), str) or not fnd[req].strip():
                    errors.append(f"定点修复补丁 upsert_findings[{idx}] 缺少 {req}")
            if fnd.get("relation_to_l1") not in RELATION_LABELS:
                errors.append(f"定点修复补丁 upsert_findings[{idx}] relation_to_l1 无效")
            if fnd.get("assessment") not in ASSESSMENT_VALUES:
                errors.append(f"定点修复补丁 upsert_findings[{idx}] assessment 无效")

    for rem_key in ("remove_measurement_ids", "remove_observation_ids", "remove_finding_ids"):
        if isinstance(patch.get(rem_key), list):
            for idx, item in enumerate(patch[rem_key]):
                if not isinstance(item, str) or not item.strip():
                    errors.append(f"定点修复补丁 {rem_key}[{idx}] 必须是非空字符串")

    return errors


def merge_fast_repair_patch(base_doc: dict, patch: dict) -> dict:
    """Apply an incremental FAST_REPAIR_PATCH_SCHEMA patch onto base_doc without mutating inputs."""
    doc = copy.deepcopy(base_doc)
    if not isinstance(patch, dict):
        return doc

    unit_by_id: dict[str, dict] = {}
    unit_samples: dict[str, set[str]] = {}
    sample_by_key: dict[tuple[str, str], dict] = {}
    for u in doc.get("study_units") or []:
        if not isinstance(u, dict) or not isinstance(u.get("unit_id"), str) or not u["unit_id"]:
            continue
        uid = u["unit_id"]
        unit_by_id[uid] = u
        sids: set[str] = set()
        for s in u.get("samples") or []:
            if isinstance(s, dict) and isinstance(s.get("sample_id"), str) and s["sample_id"]:
                sid = s["sample_id"]
                sids.add(sid)
                sample_by_key[(uid, sid)] = s
        unit_samples[uid] = sids

    # 0) Upsert test_systems and apply study_unit_updates
    if not isinstance(doc.get("test_systems"), list):
        doc["test_systems"] = []
    ts_idx_by_id: dict[str, int] = {}
    for idx, ts in enumerate(doc["test_systems"]):
        if isinstance(ts, dict) and isinstance(ts.get("system_id"), str) and ts["system_id"]:
            ts_idx_by_id[ts["system_id"]] = idx
    ts_allowed_keys = set(_TEST_SYSTEM_ITEM_SCHEMA["properties"].keys())
    for raw_ts in patch.get("upsert_test_systems") or []:
        if not isinstance(raw_ts, dict):
            continue
        ts_id = str(raw_ts.get("system_id") or "").strip()
        ts_name = str(raw_ts.get("name") or "").strip()
        ts_type = str(raw_ts.get("system_type") or "").strip()
        if not ts_id or not ts_name or ts_type not in TEST_SYSTEM_TYPES:
            continue
        ts_copy = {
            k: v.strip() for k, v in raw_ts.items() if k in ts_allowed_keys and isinstance(v, str)
        }
        ts_copy["system_id"] = ts_id
        ts_copy["name"] = ts_name
        ts_copy["system_type"] = ts_type
        if ts_id in ts_idx_by_id:
            doc["test_systems"][ts_idx_by_id[ts_id]] = ts_copy
        else:
            ts_idx_by_id[ts_id] = len(doc["test_systems"])
            doc["test_systems"].append(ts_copy)
    test_system_ids = set(ts_idx_by_id.keys())

    for upd in patch.get("study_unit_updates") or []:
        if not isinstance(upd, dict):
            continue
        uid = str(upd.get("unit_id") or "").strip()
        unit = unit_by_id.get(uid)
        if unit is None:
            continue
        lt = upd.get("limit_text")
        if isinstance(lt, str) and lt.strip():
            unit["limit_text"] = lt.strip()
        cf = upd.get("confounders")
        if isinstance(cf, str) and cf.strip():
            unit["confounders"] = cf.strip()
        mp = upd.get("missing_params")
        if isinstance(mp, list):
            cleaned_mp = [x.strip() for x in mp if isinstance(x, str) and x.strip()]
            if cleaned_mp:
                unit["missing_params"] = cleaned_mp

    # 1) Upsert locators (in-place update by locator_id, or append if new)
    if not isinstance(doc.get("locators"), list):
        doc["locators"] = []
    loc_idx_by_id: dict[str, int] = {}
    for idx, loc in enumerate(doc["locators"]):
        if isinstance(loc, dict) and isinstance(loc.get("locator_id"), str) and loc["locator_id"]:
            loc_idx_by_id[loc["locator_id"]] = idx
    for raw_loc in patch.get("upsert_locators") or []:
        if not isinstance(raw_loc, dict):
            continue
        lid = str(raw_loc.get("locator_id") or "").strip()
        page = raw_loc.get("page")
        quote = raw_loc.get("quote")
        role = raw_loc.get("evidence_role")
        if (
            not lid
            or type(page) is not int
            or page < 1
            or not isinstance(quote, str)
            or not quote.strip()
            or role not in EVIDENCE_ROLES
        ):
            continue
        loc_copy = copy.deepcopy(raw_loc)
        loc_copy["locator_id"] = lid
        loc_copy["section"] = raw_loc["section"] if isinstance(raw_loc.get("section"), str) else ""
        if lid in loc_idx_by_id:
            doc["locators"][loc_idx_by_id[lid]] = loc_copy
        else:
            loc_idx_by_id[lid] = len(doc["locators"])
            doc["locators"].append(loc_copy)
    existing_locator_ids = set(loc_idx_by_id.keys())

    # 2) Patch sample fields in-place or insert missing contrast sample when unit_id exists and name is non-empty
    for upd in patch.get("sample_updates") or []:
        if not isinstance(upd, dict):
            continue
        uid = str(upd.get("unit_id") or "").strip()
        sid = str(upd.get("sample_id") or "").strip()
        target = sample_by_key.get((uid, sid))
        if target is None:
            unit_obj = unit_by_id.get(uid)
            raw_name = upd.get("name")
            if unit_obj is None or not sid or not isinstance(raw_name, str) or not raw_name.strip():
                continue
            target = {
                "sample_id": sid,
                "name": raw_name.strip(),
                "role": upd["role"].strip() if isinstance(upd.get("role"), str) else "",
                "composition": (
                    upd["composition"].strip() if isinstance(upd.get("composition"), str) else ""
                ),
            }
            if not isinstance(unit_obj.get("samples"), list):
                unit_obj["samples"] = []
            unit_obj["samples"].append(target)
            sample_by_key[(uid, sid)] = target
            unit_samples.setdefault(uid, set()).add(sid)
        else:
            for field in ("name", "role", "composition"):
                val = upd.get(field)
                if isinstance(val, str) and val.strip():
                    target[field] = val.strip()
        ings = upd.get("ingredients")
        if (
            isinstance(ings, list)
            and ings
            and all(
                isinstance(it, dict) and isinstance(it.get("name"), str) and it["name"].strip()
                for it in ings
            )
        ):
            target["ingredients"] = copy.deepcopy(ings)
        procs = upd.get("process_params")
        if (
            isinstance(procs, list)
            and procs
            and all(
                isinstance(it, dict)
                and isinstance(it.get("param"), str)
                and it["param"].strip()
                and isinstance(it.get("value_text"), str)
                and it["value_text"].strip()
                for it in procs
            )
        ):
            target["process_params"] = copy.deepcopy(procs)

    # 3) Apply removals
    rem_m = {
        x.strip() for x in (patch.get("remove_measurement_ids") or []) if isinstance(x, str) and x
    }
    rem_o = {
        x.strip() for x in (patch.get("remove_observation_ids") or []) if isinstance(x, str) and x
    }
    rem_f = {x.strip() for x in (patch.get("remove_finding_ids") or []) if isinstance(x, str) and x}

    if not isinstance(doc.get("measurements"), list):
        doc["measurements"] = []
    if rem_m:
        doc["measurements"] = [
            m
            for m in doc["measurements"]
            if not (isinstance(m, dict) and str(m.get("measurement_id") or "").strip() in rem_m)
        ]

    if not isinstance(doc.get("observations"), list):
        doc["observations"] = []
    if rem_o:
        doc["observations"] = [
            o
            for o in doc["observations"]
            if not (isinstance(o, dict) and str(o.get("observation_id") or "").strip() in rem_o)
        ]

    if not isinstance(doc.get("findings"), list):
        doc["findings"] = []
    if rem_f:
        doc["findings"] = [
            f
            for f in doc["findings"]
            if not (isinstance(f, dict) and str(f.get("finding_id") or "").strip() in rem_f)
        ]

    # 4) Upsert measurements
    meas_idx_by_id: dict[str, int] = {}
    for idx, m in enumerate(doc["measurements"]):
        if isinstance(m, dict) and isinstance(m.get("measurement_id"), str) and m["measurement_id"]:
            meas_idx_by_id[m["measurement_id"]] = idx
    existing_measurement_ids = set(meas_idx_by_id.keys())
    existing_meas_keys = {_meas_dedup_key(m) for m in doc["measurements"] if isinstance(m, dict)}

    for raw_m in patch.get("upsert_measurements") or []:
        if not isinstance(raw_m, dict):
            continue
        uid = raw_m.get("unit_id")
        sid = raw_m.get("sample_id")
        if not isinstance(uid, str) or uid not in unit_samples:
            continue
        if not isinstance(sid, str) or sid not in unit_samples[uid]:
            continue
        if not isinstance(raw_m.get("metric"), str) or not raw_m["metric"].strip():
            continue
        if not isinstance(raw_m.get("value_text"), str) or not raw_m["value_text"].strip():
            continue
        valid_lids = [
            lid
            for lid in (raw_m.get("locator_ids") or [])
            if isinstance(lid, str) and lid in existing_locator_ids
        ]
        if not valid_lids:
            continue
        m = copy.deepcopy(raw_m)
        m["locator_ids"] = valid_lids
        if "data_origin" in m and m["data_origin"] not in DATA_ORIGIN_VALUES:
            m["data_origin"] = "table_measured"
        if "measurement_object" in m and m["measurement_object"] not in MEASUREMENT_OBJECT_VALUES:
            m.pop("measurement_object", None)
        if "metric_direction" in m and m["metric_direction"] not in METRIC_DIRECTION_VALUES:
            m.pop("metric_direction", None)
        ts_id = m.get("test_system_id")
        if ts_id is not None and (
            not isinstance(ts_id, str) or (ts_id.strip() and ts_id not in test_system_ids)
        ):
            m.pop("test_system_id", None)
        if "value_num" in m and not (
            m["value_num"] is None
            or (isinstance(m["value_num"], (int, float)) and not isinstance(m["value_num"], bool))
        ):
            m.pop("value_num", None)
        if "is_approx" in m and not isinstance(m["is_approx"], bool):
            m.pop("is_approx", None)
        for k in (
            "unit",
            "conditions",
            "baseline_delta",
            "uncertainty",
            "replicates",
            "measurement_basis",
        ):
            if k in m and not isinstance(m[k], str):
                m.pop(k, None)

        mid = str(m.get("measurement_id") or "").strip()
        if mid and mid in meas_idx_by_id:
            m["measurement_id"] = mid
            doc["measurements"][meas_idx_by_id[mid]] = m
            existing_meas_keys = {
                _meas_dedup_key(x) for x in doc["measurements"] if isinstance(x, dict)
            }
        else:
            key = _meas_dedup_key(m)
            if key in existing_meas_keys:
                continue
            m["measurement_id"] = _alloc_patch_id(mid, "M_fix_", existing_measurement_ids)
            meas_idx_by_id[m["measurement_id"]] = len(doc["measurements"])
            doc["measurements"].append(m)
            existing_meas_keys.add(key)

    # 5) Upsert observations
    obs_idx_by_id: dict[str, int] = {}
    for idx, o in enumerate(doc["observations"]):
        if isinstance(o, dict) and isinstance(o.get("observation_id"), str) and o["observation_id"]:
            obs_idx_by_id[o["observation_id"]] = idx
    existing_observation_ids = set(obs_idx_by_id.keys())

    for raw_o in patch.get("upsert_observations") or []:
        if not isinstance(raw_o, dict):
            continue
        uid = raw_o.get("unit_id")
        if not isinstance(uid, str) or uid not in unit_samples:
            continue
        if not isinstance(raw_o.get("method"), str) or not raw_o["method"].strip():
            continue
        if not isinstance(raw_o.get("summary"), str) or not raw_o["summary"].strip():
            continue
        valid_lids = [
            lid
            for lid in (raw_o.get("locator_ids") or [])
            if isinstance(lid, str) and lid in existing_locator_ids
        ]
        if not valid_lids:
            continue
        obs = {k: copy.deepcopy(v) for k, v in raw_o.items() if k in _OBSERVATION_KEYS}
        obs["sample_ids"] = [
            s
            for s in (obs.get("sample_ids") or [])
            if isinstance(s, str) and s in unit_samples[uid]
        ]
        obs["locator_ids"] = valid_lids
        if (
            "observation_object" in obs
            and obs["observation_object"] not in MEASUREMENT_OBJECT_VALUES
        ):
            obs.pop("observation_object", None)
        ts_id = obs.get("test_system_id")
        if ts_id is not None and (
            not isinstance(ts_id, str) or (ts_id.strip() and ts_id not in test_system_ids)
        ):
            obs.pop("test_system_id", None)

        if "conditions" in obs and not isinstance(obs["conditions"], str):
            obs.pop("conditions", None)

        oid = str(obs.get("observation_id") or "").strip()
        if oid and oid in obs_idx_by_id:
            obs["observation_id"] = oid
            doc["observations"][obs_idx_by_id[oid]] = obs
        else:
            obs["observation_id"] = _alloc_patch_id(oid, "O_fix_", existing_observation_ids)
            obs_idx_by_id[obs["observation_id"]] = len(doc["observations"])
            doc["observations"].append(obs)

    # 6) Prune dangling measurement/observation references on remaining findings
    final_meas_ids = set(meas_idx_by_id.keys())
    final_obs_ids = set(obs_idx_by_id.keys())
    for f in doc["findings"]:
        if not isinstance(f, dict):
            continue
        if isinstance(f.get("measurement_ids"), list):
            f["measurement_ids"] = [
                mid
                for mid in f["measurement_ids"]
                if isinstance(mid, str) and mid in final_meas_ids
            ]
        if isinstance(f.get("observation_ids"), list):
            f["observation_ids"] = [
                oid for oid in f["observation_ids"] if isinstance(oid, str) and oid in final_obs_ids
            ]

    # 7) Upsert findings
    fnd_idx_by_id: dict[str, int] = {}
    for idx, f in enumerate(doc["findings"]):
        if isinstance(f, dict) and isinstance(f.get("finding_id"), str) and f["finding_id"]:
            fnd_idx_by_id[f["finding_id"]] = idx
    existing_finding_ids = set(fnd_idx_by_id.keys())

    for raw_f in patch.get("upsert_findings") or []:
        if not isinstance(raw_f, dict):
            continue
        uid = raw_f.get("unit_id")
        if not isinstance(uid, str) or uid not in unit_samples:
            continue
        if raw_f.get("relation_to_l1") not in RELATION_LABELS:
            continue
        if raw_f.get("assessment") not in ASSESSMENT_VALUES:
            continue
        if not isinstance(raw_f.get("statement"), str) or not raw_f["statement"].strip():
            continue
        valid_lids = [
            lid
            for lid in (raw_f.get("locator_ids") or [])
            if isinstance(lid, str) and lid in existing_locator_ids
        ]
        if not valid_lids:
            continue

        fnd = copy.deepcopy(raw_f)
        fnd["locator_ids"] = valid_lids
        fnd["measurement_ids"] = [
            mid
            for mid in (fnd.get("measurement_ids") or [])
            if isinstance(mid, str) and mid in final_meas_ids
        ]
        if "observation_ids" in fnd:
            if isinstance(fnd.get("observation_ids"), list):
                fnd["observation_ids"] = [
                    oid
                    for oid in fnd["observation_ids"]
                    if isinstance(oid, str) and oid in final_obs_ids
                ]
            else:
                fnd.pop("observation_ids", None)
        if "evidence_basis" in fnd and fnd["evidence_basis"] not in EVIDENCE_BASIS_VALUES:
            fnd.pop("evidence_basis", None)
        if "claim_type" in fnd and fnd["claim_type"] not in CLAIM_TYPE_VALUES:
            fnd.pop("claim_type", None)
        if "evidence_quality" in fnd:
            eq = fnd.get("evidence_quality")
            if isinstance(eq, dict):
                fnd["evidence_quality"] = {k: str(eq.get(k) or "") for k in EVIDENCE_QUALITY_KEYS}
            else:
                fnd.pop("evidence_quality", None)

        for k in ("conditions", "assessment_rationale", "applicable_scope", "confounder_note"):
            if k in fnd and not isinstance(fnd[k], str):
                fnd.pop(k, None)

        fid = str(fnd.get("finding_id") or "").strip()
        if fid and fid in fnd_idx_by_id:
            fnd["finding_id"] = fid
            doc["findings"][fnd_idx_by_id[fid]] = fnd
        else:
            fnd["finding_id"] = _alloc_patch_id(fid, "F_fix_", existing_finding_ids)
            fnd_idx_by_id[fnd["finding_id"]] = len(doc["findings"])
            doc["findings"].append(fnd)

    return doc
