"""Deterministic quantitative modeling, RAS label-permutation audit, and ML readiness diagnostics."""

from __future__ import annotations

import math
import re
from collections import Counter
from typing import Any

import numpy as np
from sklearn.ensemble import ExtraTreesRegressor
from sklearn.impute import SimpleImputer
from sklearn.linear_model import Ridge
from sklearn.model_selection import GroupKFold
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

from . import export, schemas

_LEAD_NUM_RE = re.compile(
    r"^\s*(?:约|≈|~)?\s*([+-]?\d+(?:\.\d+)?)\s*(?:[×xX*]\s*10\s*\^?\s*([+-]?\d+)|[eE]([+-]?\d+))?"
)
_COMP_SPLIT_RE = re.compile(r"[,，;；/|+&()（）\[\]【】:\s]+")


def _parse_leading_number(text: str) -> float | None:
    """Parse a scalar/scientific number, falling back to a leading numeric token (e.g. '5 wt%')."""
    val, _ = schemas.parse_numeric_value(text)
    if val is not None:
        return val
    raw = (text or "").strip().replace("−", "-").replace(",", "")
    if not raw:
        return None
    m = _LEAD_NUM_RE.match(raw)
    if not m:
        return None
    base = float(m.group(1))
    exp_str = m.group(2) if m.group(2) is not None else m.group(3)
    if exp_str is not None:
        try:
            out = base * (10.0 ** int(exp_str))
        except OverflowError:
            return None
        return out if math.isfinite(out) else None
    return base if math.isfinite(base) else None


def _norm_key(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip())


def _safe_spearman(y_true: np.ndarray, y_pred: np.ndarray) -> float:
    """Compute Spearman rank correlation without NaN on constant or degenerate arrays."""
    if y_true.size < 2 or y_pred.size != y_true.size:
        return 0.0
    if not (np.all(np.isfinite(y_true)) and np.all(np.isfinite(y_pred))):
        return 0.0
    if np.ptp(y_true) == 0.0 or np.ptp(y_pred) == 0.0:
        return 0.0

    def _avg_ranks(arr: np.ndarray) -> np.ndarray:
        order = np.argsort(arr, kind="mergesort")
        ranks = np.empty(arr.size, dtype=np.float64)
        sorted_arr = arr[order]
        i = 0
        while i < arr.size:
            j = i + 1
            while j < arr.size and sorted_arr[j] == sorted_arr[i]:
                j += 1
            avg_rank = 0.5 * (i + j - 1) + 1.0
            ranks[order[i:j]] = avg_rank
            i = j
        return ranks

    r_true = _avg_ranks(y_true)
    r_pred = _avg_ranks(y_pred)
    rt_c = r_true - np.mean(r_true)
    rp_c = r_pred - np.mean(r_pred)
    denom = float(np.sqrt(np.sum(rt_c * rt_c) * np.sum(rp_c * rp_c)))
    if denom <= 0.0 or not math.isfinite(denom):
        return 0.0
    corr = float(np.sum(rt_c * rp_c) / denom)
    return corr if math.isfinite(corr) else 0.0


def _compute_ndcg_at_k(
    y_true: np.ndarray, y_pred: np.ndarray, *, direction: str, k: int = 10
) -> float:
    """Compute NDCG@k respecting metric direction ('lower_is_better' ranks smaller values higher)."""
    n = y_true.size
    if n == 0 or y_pred.size != n:
        return 0.0
    desirability = -y_true if direction == "lower_is_better" else y_true
    d_min = float(np.min(desirability))
    d_max = float(np.max(desirability))
    if d_max <= d_min:
        return 1.0
    rel = (desirability - d_min) / (d_max - d_min)
    gains = np.power(2.0, rel) - 1.0
    top_k = min(k, n)
    discounts = np.log2(np.arange(2, top_k + 2, dtype=np.float64))
    pred_order = (
        np.argsort(y_pred, kind="mergesort")
        if direction == "lower_is_better"
        else np.argsort(-y_pred, kind="mergesort")
    )
    ideal_order = np.argsort(-gains, kind="mergesort")
    dcg = float(np.sum(gains[pred_order[:top_k]] / discounts))
    idcg = float(np.sum(gains[ideal_order[:top_k]] / discounts))
    return float(dcg / idcg) if idcg > 0.0 else 0.0


def _scale_feature_value(val: float, raw_unit: str) -> tuple[float, str]:
    norm_u = export.normalize_unit(raw_unit)
    scaled_val, scaled_u = export.scale_to_canonical_unit(val, norm_u)
    return (float(scaled_val) if scaled_val is not None else val), scaled_u


def _extract_sample_features(sample: dict[str, Any]) -> dict[str, float]:
    """Extract deterministic numeric and presence features from a merged sample record."""
    feats: dict[str, float] = {}
    ingredients = sample.get("ingredients") or []
    for ing in ingredients:
        name = _norm_key(str(ing.get("name") or ""))
        if not name:
            continue
        feats[f"ing_has::{name}"] = 1.0
        amt = _parse_leading_number(str(ing.get("amount_text") or ""))
        if amt is not None:
            scaled_amt, scaled_u = _scale_feature_value(amt, str(ing.get("unit") or ""))
            amt_key = f"ing_amt::{name} [{scaled_u}]" if scaled_u else f"ing_amt::{name}"
            feats[amt_key] = scaled_amt
        for prop_item in ing.get("properties") or []:
            if not isinstance(prop_item, dict):
                continue
            p_name = _norm_key(str(prop_item.get("prop") or ""))
            if not p_name:
                continue
            raw_num = prop_item.get("value_num")
            if isinstance(raw_num, (int, float)) and not isinstance(raw_num, bool):
                p_val = float(raw_num) if math.isfinite(float(raw_num)) else None
            else:
                p_val = _parse_leading_number(str(prop_item.get("value_text") or ""))
            if p_val is not None:
                scaled_pv, scaled_pu = _scale_feature_value(p_val, str(prop_item.get("unit") or ""))
                prop_key = (
                    f"ing_prop::{name}::{p_name} [{scaled_pu}]"
                    if scaled_pu
                    else f"ing_prop::{name}::{p_name}"
                )
                feats[prop_key] = scaled_pv

    for pp in sample.get("process_params") or []:
        param = _norm_key(str(pp.get("param") or ""))
        if not param:
            continue
        stage = _norm_key(str(pp.get("stage") or ""))
        p_val = _parse_leading_number(str(pp.get("value_text") or ""))
        if p_val is not None:
            scaled_pv, scaled_pu = _scale_feature_value(p_val, str(pp.get("unit") or ""))
            base_key = f"proc::{stage}::{param}" if stage else f"proc::{param}"
            key = f"{base_key} [{scaled_pu}]" if scaled_pu else base_key
            feats[key] = scaled_pv

    route = _norm_key(str(sample.get("process_route") or ""))
    if route:
        feats[f"route::{route}"] = 1.0
    family = _norm_key(str(sample.get("material_family") or ""))
    if family:
        feats[f"family::{family}"] = 1.0
    for tag in sample.get("modification_tags") or []:
        t = _norm_key(str(tag or ""))
        if t:
            feats[f"tag::{t}"] = 1.0

    if not ingredients:
        comp = str(sample.get("composition") or "").strip()
        if comp:
            tokens = [tok for tok in _COMP_SPLIT_RE.split(comp) if len(tok) >= 2]
            for tok in tokens[:8]:
                if _parse_leading_number(tok) is None:
                    feats[f"comp::{tok.lower()}"] = 1.0
    return feats


def extract_domain_modeling_dataset(
    materials: list[dict], *, domain_code: str = ""
) -> dict[str, Any]:
    """Build a deterministic X+Y modeling dataset from confirmed materials (excluding model_predicted Y)."""
    samples_map: dict[tuple[str, str], dict[str, Any]] = {}
    metric_raw: dict[str, list[dict[str, Any]]] = {}
    metric_diag: dict[str, dict[str, int]] = {}
    excluded_predicted = 0
    seen_materials: set[str] = set()

    for idx, mat in enumerate(materials or []):
        if not isinstance(mat, dict):
            continue
        mid = str(mat.get("material_id") or f"MAT-{idx + 1}").strip()
        draft = mat.get("three_layer_draft") or mat.get("three_layer") or {}
        if not isinstance(draft, dict):
            continue
        seen_materials.add(mid)

        merged_samples: dict[str, dict[str, Any]] = {}
        for unit in draft.get("study_units") or []:
            if not isinstance(unit, dict):
                continue
            u_conf = str(unit.get("confounders") or "").strip()
            for sample in unit.get("samples") or []:
                if not isinstance(sample, dict):
                    continue
                sid = str(sample.get("sample_id") or "").strip()
                if not sid:
                    continue
                entry = merged_samples.get(sid)
                if entry is None:
                    entry = {
                        "material_id": mid,
                        "sample_id": sid,
                        "sample_name": str(sample.get("name") or sid).strip(),
                        "process_route": str(sample.get("process_route") or "").strip(),
                        "material_family": str(sample.get("material_family") or "").strip(),
                        "modification_tags": [],
                        "composition": str(sample.get("composition") or "").strip(),
                        "ingredients": [],
                        "process_params": [],
                        "has_confounders": bool(u_conf),
                    }
                    merged_samples[sid] = entry
                else:
                    if u_conf:
                        entry["has_confounders"] = True
                    cand_comp = str(sample.get("composition") or "").strip()
                    if len(cand_comp) > len(entry["composition"]):
                        entry["composition"] = cand_comp
                    for fld in ("process_route", "material_family"):
                        if not entry[fld] and str(sample.get(fld) or "").strip():
                            entry[fld] = str(sample.get(fld) or "").strip()
                for tag in sample.get("modification_tags") or []:
                    t = str(tag or "").strip()
                    if t and t not in entry["modification_tags"]:
                        entry["modification_tags"].append(t)
                for ing in sample.get("ingredients") or []:
                    if isinstance(ing, dict) and str(ing.get("name") or "").strip():
                        entry["ingredients"].append(ing)
                for pp in sample.get("process_params") or []:
                    if isinstance(pp, dict) and str(pp.get("param") or "").strip():
                        entry["process_params"].append(pp)

        for sid, entry in merged_samples.items():
            entry["features"] = _extract_sample_features(entry)
            samples_map[(mid, sid)] = entry

        for meas in draft.get("measurements") or []:
            if not isinstance(meas, dict):
                continue
            sid = str(meas.get("sample_id") or "").strip()
            clean_m, extracted_u = schemas.strip_metric_unit_parens(
                str(meas.get("metric") or "").strip()
            )
            m_name = schemas.humanize_metric(clean_m)
            if not m_name:
                continue
            origin = schemas.infer_data_origin(meas)
            if origin == "model_predicted":
                excluded_predicted += 1
                continue

            diag = metric_diag.setdefault(
                m_name,
                {
                    "total_meas": 0,
                    "explicit_value_num": 0,
                    "parseable_numeric": 0,
                    "has_object": 0,
                    "has_basis": 0,
                },
            )
            diag["total_meas"] += 1
            raw_vnum = meas.get("value_num")
            has_explicit_num = (
                isinstance(raw_vnum, (int, float))
                and not isinstance(raw_vnum, bool)
                and math.isfinite(float(raw_vnum))
            )
            if has_explicit_num:
                diag["explicit_value_num"] += 1
            if str(meas.get("measurement_object") or "").strip():
                diag["has_object"] += 1
            if str(meas.get("measurement_basis") or "").strip():
                diag["has_basis"] += 1

            num_val = float(raw_vnum) if has_explicit_num else None
            if num_val is None:
                parsed_val, _ = schemas.parse_numeric_value(str(meas.get("value_text") or ""))
                num_val = parsed_val
            raw_unit = str(meas.get("unit") or "").strip() or extracted_u
            norm_u = export.normalize_unit(raw_unit)
            canon_val, canon_u = export.canonicalize_value_and_unit(num_val, norm_u, metric=m_name)
            canon_val, canon_u = export.scale_to_canonical_unit(canon_val, canon_u)
            if canon_val is not None and math.isfinite(canon_val):
                diag["parseable_numeric"] += 1
                if (mid, sid) in samples_map:
                    metric_raw.setdefault(m_name, []).append(
                        {
                            "sample_key": (mid, sid),
                            "material_id": mid,
                            "sample_name": samples_map[(mid, sid)]["sample_name"],
                            "y": float(canon_val),
                            "unit": canon_u,
                            "origin": origin,
                        }
                    )

    metrics_out: dict[str, dict[str, Any]] = {}
    for m_name, diag in metric_diag.items():
        raw_items = metric_raw.get(m_name, [])
        unit_counts = Counter(item["unit"] for item in raw_items)
        dominant_unit = ""
        if unit_counts:
            dominant_unit = sorted(
                unit_counts.items(), key=lambda kv: (-kv[1], kv[0] == "", kv[0])
            )[0][0]
        grouped_y: dict[tuple[str, str], list[float]] = {}
        sample_meta: dict[tuple[str, str], tuple[str, str]] = {}
        for item in raw_items:
            if item["unit"] != dominant_unit:
                continue
            sk = item["sample_key"]
            grouped_y.setdefault(sk, []).append(item["y"])
            sample_meta[sk] = (item["material_id"], item["sample_name"])

        records = [
            {
                "sample_key": sk,
                "material_id": sample_meta[sk][0],
                "sample_name": sample_meta[sk][1],
                "y": float(np.median(vals)),
                "unit": dominant_unit,
            }
            for sk, vals in sorted(grouped_y.items())
        ]
        metrics_out[m_name] = {
            "metric": m_name,
            "direction": schemas.infer_metric_direction(m_name),
            "dominant_unit": dominant_unit,
            "unit_counts": dict(unit_counts),
            "records": records,
            "n_samples": len(records),
            "n_papers": len({r["material_id"] for r in records}),
            "diag": diag,
        }

    total_samples = len(samples_map)
    ing_cov = sum(1 for s in samples_map.values() if s["ingredients"])
    pp_cov = sum(1 for s in samples_map.values() if s["process_params"])
    conf_cov = sum(1 for s in samples_map.values() if s["has_confounders"])
    return {
        "domain_code": domain_code,
        "n_materials": len(seen_materials),
        "n_samples": total_samples,
        "excluded_model_predicted_count": excluded_predicted,
        "coverage": {
            "ingredients_count": ing_cov,
            "ingredients_rate": round(ing_cov / total_samples, 4) if total_samples else 0.0,
            "process_params_count": pp_cov,
            "process_params_rate": round(pp_cov / total_samples, 4) if total_samples else 0.0,
            "confounders_count": conf_cov,
            "confounders_rate": round(conf_cov / total_samples, 4) if total_samples else 0.0,
        },
        "samples": samples_map,
        "metrics": metrics_out,
    }


def _diagnose_from_dataset(ds: dict[str, Any], *, top_k_metrics: int = 12) -> dict[str, Any]:
    """Build ML readiness diagnostics from a pre-extracted modeling dataset."""
    domain_code = str(ds.get("domain_code") or "")
    cov = ds["coverage"]
    metric_rows: list[dict[str, Any]] = []
    for m_name, info in ds["metrics"].items():
        diag = info["diag"]
        tot = max(1, diag["total_meas"])
        n_samples = info["n_samples"]
        n_papers = info["n_papers"]
        metric_rows.append(
            {
                "metric": m_name,
                "direction": info["direction"],
                "n_samples": n_samples,
                "n_papers": n_papers,
                "dominant_unit": info["dominant_unit"],
                "explicit_value_num_rate": round(diag["explicit_value_num"] / tot, 4),
                "parseable_numeric_rate": round(diag["parseable_numeric"] / tot, 4),
                "measurement_object_rate": round(diag["has_object"] / tot, 4),
                "measurement_basis_rate": round(diag["has_basis"] / tot, 4),
                "modelable": bool(n_samples >= 15 and n_papers >= 5),
            }
        )

    metric_rows.sort(key=lambda r: (-r["n_samples"], -r["n_papers"], r["metric"]))
    top_metrics = metric_rows[: max(1, top_k_metrics)]
    modelable_metrics = [r["metric"] for r in metric_rows if r["modelable"]]

    bottlenecks: list[str] = []
    if ds["n_materials"] == 0 or ds["n_samples"] == 0:
        bottlenecks.append("领域暂无已确认结构化样品数据，无法建立定量模型")
    else:
        if cov["ingredients_rate"] < 0.6:
            bottlenecks.append(
                f"结构化配方 ingredients 覆盖率偏低（{cov['ingredients_rate']:.0%}），建议优先补齐存量组分与用量"
            )
        if cov["process_params_rate"] < 0.5:
            bottlenecks.append(
                f"工艺参数 process_params 覆盖率偏低（{cov['process_params_rate']:.0%}），工艺差异易成为隐性混杂"
            )
        if cov["confounders_rate"] < 0.3:
            bottlenecks.append(
                f"混杂警示 confounders 标注率偏低（{cov['confounders_rate']:.0%}），跨文献比较需注意工况对齐"
            )
        if not modelable_metrics:
            bottlenecks.append("当前无单一指标同时满足 n_samples>=15 且 n_papers>=5 的建模门槛")
        if top_metrics:
            avg_vnum = float(np.mean([r["explicit_value_num_rate"] for r in top_metrics[:5]]))
            avg_obj = float(np.mean([r["measurement_object_rate"] for r in top_metrics[:5]]))
            if avg_vnum < 0.5:
                bottlenecks.append(
                    f"高频指标显式 value_num 填充率仅 {avg_vnum:.0%}，建议回填结构化数值字段"
                )
            if avg_obj < 0.5:
                bottlenecks.append(
                    f"高频指标 measurement_object 分层标注率仅 {avg_obj:.0%}，存在异对象混算风险"
                )

    return {
        "domain_code": domain_code,
        "n_materials": ds["n_materials"],
        "n_samples": ds["n_samples"],
        "excluded_model_predicted_count": ds["excluded_model_predicted_count"],
        "ingredients_coverage_rate": cov["ingredients_rate"],
        "process_params_coverage_rate": cov["process_params_rate"],
        "confounders_coverage_rate": cov["confounders_rate"],
        "metrics": top_metrics,
        "modelable_metrics": modelable_metrics,
        "missing_bottlenecks": bottlenecks,
    }


def diagnose_domain_ml_readiness(
    materials: list[dict], *, domain_code: str = "", top_k_metrics: int = 12
) -> dict[str, Any]:
    """Diagnose domain stock data readiness for deterministic quantitative modeling."""
    ds = extract_domain_modeling_dataset(materials, domain_code=domain_code)
    return _diagnose_from_dataset(ds, top_k_metrics=top_k_metrics)


def _build_pipelines(random_state: int) -> dict[str, Pipeline]:
    return {
        "ridge": Pipeline(
            [
                ("imputer", SimpleImputer(strategy="median", keep_empty_features=True)),
                ("scaler", StandardScaler()),
                ("model", Ridge(alpha=1.0)),
            ]
        ),
        "extra_trees": Pipeline(
            [
                ("imputer", SimpleImputer(strategy="median", keep_empty_features=True)),
                (
                    "model",
                    ExtraTreesRegressor(
                        n_estimators=64,
                        min_samples_leaf=2,
                        random_state=random_state,
                    ),
                ),
            ]
        ),
    }


def _run_group_cv_oof(
    pipe: Pipeline, X: np.ndarray, y: np.ndarray, groups: np.ndarray, n_splits: int
) -> np.ndarray:
    gkf = GroupKFold(n_splits=n_splits)
    oof = np.zeros(y.size, dtype=np.float64)
    for train_idx, test_idx in gkf.split(X, y, groups):
        pipe.fit(X[train_idx], y[train_idx])
        oof[test_idx] = pipe.predict(X[test_idx])
    return oof


def fit_and_audit_metric(
    dataset: dict[str, Any],
    metric: str,
    *,
    min_samples: int = 15,
    min_papers: int = 5,
    n_bootstrap: int = 8,
    n_permutations: int = 4,
    random_state: int = 42,
) -> dict[str, Any]:
    """Fit paper-grouped CV models for one metric and run RAS label-permutation audit."""
    clean_m, _ = schemas.strip_metric_unit_parens(metric)
    norm_metric = schemas.humanize_metric(clean_m) if clean_m else metric
    metrics_dict = dataset.get("metrics") or {}
    m_info = metrics_dict.get(metric) or metrics_dict.get(norm_metric)
    direction = (
        m_info["direction"]
        if m_info is not None
        else schemas.infer_metric_direction(norm_metric or metric)
    )
    effective_min_papers = max(2, min_papers)
    if not m_info or m_info["n_samples"] < min_samples or m_info["n_papers"] < effective_min_papers:
        n_s = m_info["n_samples"] if m_info else 0
        n_p = m_info["n_papers"] if m_info else 0
        return {
            "metric": m_info["metric"] if m_info else (norm_metric or metric),
            "direction": direction,
            "dominant_unit": m_info["dominant_unit"] if m_info else "",
            "n_samples": n_s,
            "n_papers": n_p,
            "status": "insufficient_data",
            "procedure_audit_passed": False,
            "predictions_withheld": True,
            "reason": f"样本或论文数不足（当前 {n_s} 样品 / {n_p} 篇，要求 >= {min_samples} 样品且 >= {effective_min_papers} 篇）",
            "feature_drivers": [],
            "exploration_hints": [],
        }

    records = m_info["records"]
    samples_map = dataset["samples"]
    all_feat_names = sorted(
        {fname for rec in records for fname in samples_map[rec["sample_key"]]["features"]}
    )
    n_rows = len(records)
    raw_cols: list[tuple[str, np.ndarray]] = []
    for fname in all_feat_names:
        is_binary = fname.startswith(("ing_has::", "route::", "family::", "tag::", "comp::"))
        col = np.array(
            [
                samples_map[rec["sample_key"]]["features"].get(fname, 0.0 if is_binary else np.nan)
                for rec in records
            ],
            dtype=np.float64,
        )
        valid = col[np.isfinite(col)]
        if valid.size >= 2 and float(np.ptp(valid)) > 0.0:
            raw_cols.append((fname, col))

    if not raw_cols:
        return {
            "metric": m_info["metric"],
            "direction": direction,
            "dominant_unit": m_info["dominant_unit"],
            "n_samples": n_rows,
            "n_papers": m_info["n_papers"],
            "status": "insufficient_features",
            "procedure_audit_passed": False,
            "predictions_withheld": True,
            "reason": "缺少具有方差的有效配方或工艺特征，无法建模",
            "feature_drivers": [],
            "exploration_hints": [],
        }

    feat_names = [c[0] for c in raw_cols]
    X = np.column_stack([c[1] for c in raw_cols])
    y = np.array([rec["y"] for rec in records], dtype=np.float64)
    groups = np.array([rec["material_id"] for rec in records])
    n_splits = min(5, m_info["n_papers"])

    candidates: dict[str, dict[str, float]] = {}
    for model_name, pipe in _build_pipelines(random_state).items():
        oof = _run_group_cv_oof(pipe, X, y, groups, n_splits)
        candidates[model_name] = {
            "oof_spearman": round(_safe_spearman(y, oof), 4),
            "oof_ndcg10": round(_compute_ndcg_at_k(y, oof, direction=direction, k=10), 4),
            "oof_mae": round(float(np.mean(np.abs(y - oof))), 4),
        }

    best_model = sorted(
        candidates.items(),
        key=lambda kv: (-kv[1]["oof_spearman"], -kv[1]["oof_ndcg10"], kv[1]["oof_mae"], kv[0]),
    )[0][0]
    best_scores = candidates[best_model]

    # RAS Procedure Audit: permute Y n_permutations times with fixed X & GroupKFold
    rng = np.random.default_rng(random_state)
    perm_spearmans: list[float] = []
    for p_idx in range(max(1, n_permutations)):
        y_perm = rng.permutation(y)
        p_pipe = _build_pipelines(random_state + p_idx + 1)[best_model]
        p_oof = _run_group_cv_oof(p_pipe, X, y_perm, groups, n_splits)
        perm_spearmans.append(_safe_spearman(y_perm, p_oof))
    perm_mean_spearman = round(float(np.mean(perm_spearmans)), 4)

    oof_sp = best_scores["oof_spearman"]
    audit_passed = bool(
        (perm_mean_spearman < 0.25)
        and (oof_sp >= 0.25)
        and (oof_sp > max(0.0, perm_mean_spearman) + 0.15)
    )

    drivers: list[dict[str, Any]] = []
    hints: list[dict[str, Any]] = []
    if audit_passed:
        boot_rng = np.random.default_rng(random_state + 1000)
        boot_preds = np.zeros((max(1, n_bootstrap), n_rows), dtype=np.float64)
        imp_accum = np.zeros(len(feat_names), dtype=np.float64)
        coef_accum = np.zeros(len(feat_names), dtype=np.float64)
        for b_idx in range(max(1, n_bootstrap)):
            b_idx_arr = boot_rng.integers(0, n_rows, size=n_rows)
            b_pipe = _build_pipelines(random_state + 2000 + b_idx)[best_model]
            b_pipe.fit(X[b_idx_arr], y[b_idx_arr])
            boot_preds[b_idx] = b_pipe.predict(X)
            est = b_pipe.named_steps["model"]
            if best_model == "ridge":
                coefs = np.asarray(est.coef_, dtype=np.float64)
                imp_accum += np.abs(coefs)
                coef_accum += coefs
            else:
                imp_accum += np.asarray(est.feature_importances_, dtype=np.float64)

        imp_mean = imp_accum / max(1, n_bootstrap)
        coef_mean = coef_accum / max(1, n_bootstrap)
        top_feat_idx = np.argsort(-imp_mean)[:6]
        for fi in top_feat_idx:
            if imp_mean[fi] <= 0.0:
                continue
            if best_model == "ridge":
                sign = "positive" if coef_mean[fi] >= 0 else "negative"
            else:
                col_vals = X[:, fi]
                valid_mask = np.isfinite(col_vals)
                sp_f = (
                    _safe_spearman(col_vals[valid_mask], y[valid_mask])
                    if np.sum(valid_mask) >= 3
                    else 0.0
                )
                sign = "positive" if sp_f > 0.05 else ("negative" if sp_f < -0.05 else "mixed")
            drivers.append(
                {
                    "feature": feat_names[fi],
                    "importance": round(float(imp_mean[fi]), 4),
                    "effect_direction": sign,
                }
            )

        pred_mean = np.mean(boot_preds, axis=0)
        pred_std = np.std(boot_preds, axis=0)
        desir = -pred_mean if direction == "lower_is_better" else pred_mean
        desir_z = (desir - np.mean(desir)) / (np.std(desir) + 1e-9)
        std_z = (pred_std - np.mean(pred_std)) / (np.std(pred_std) + 1e-9)
        acq = 0.55 * desir_z + 0.45 * std_z
        for idx in np.argsort(-acq)[:3]:
            rec = records[int(idx)]
            hints.append(
                {
                    "sample_name": rec["sample_name"],
                    "material_id": rec["material_id"],
                    "pred_mean": round(float(pred_mean[idx]), 4),
                    "pred_std": round(float(pred_std[idx]), 4),
                    "observed_y": round(float(rec["y"]), 4),
                    "unit": m_info["dominant_unit"],
                }
            )

    return {
        "metric": m_info["metric"],
        "direction": direction,
        "dominant_unit": m_info["dominant_unit"],
        "n_samples": n_rows,
        "n_papers": m_info["n_papers"],
        "n_features": len(feat_names),
        "n_splits": n_splits,
        "status": "passed" if audit_passed else "audit_failed",
        "winning_model": best_model,
        "oof_spearman": best_scores["oof_spearman"],
        "oof_ndcg10": best_scores["oof_ndcg10"],
        "oof_mae": best_scores["oof_mae"],
        "candidates": candidates,
        "n_permutations": max(1, n_permutations),
        "perm_mean_spearman": perm_mean_spearman,
        "procedure_audit_passed": audit_passed,
        "predictions_withheld": not audit_passed,
        "reason": (
            ""
            if audit_passed
            else f"未通过 RAS 置换审计（OOF Spearman={oof_sp:.3f}, 置换均值={perm_mean_spearman:.3f}），已扣留预测"
        ),
        "feature_drivers": drivers,
        "exploration_hints": hints,
    }


def render_model_insights_markdown(
    materials: list[dict],
    *,
    domain_code: str = "",
    domain_name: str = "",
    target_metrics: list[str] | None = None,
    max_metrics: int = 4,
) -> str:
    """Render concise read-only modeling & RAS audit insights (<= 80 lines) for rd_plan sandbox."""
    ds = extract_domain_modeling_dataset(materials, domain_code=domain_code)
    readiness = _diagnose_from_dataset(ds)
    title_domain = domain_name or domain_code or "当前领域"

    lines: list[str] = [
        f"# 定量建模与 RAS 审计摘要（{title_domain}）",
        "",
        "## 1. 存量可建模性诊断",
        (
            f"- 已确认素材：{readiness['n_materials']} 篇 / 样品：{readiness['n_samples']} 条"
            f"（已剔除 `model_predicted` 实测 {readiness['excluded_model_predicted_count']} 条）"
        ),
        (
            f"- 结构化覆盖率：ingredients={readiness['ingredients_coverage_rate']:.0%}，"
            f"process_params={readiness['process_params_coverage_rate']:.0%}，"
            f"confounders={readiness['confounders_coverage_rate']:.0%}"
        ),
    ]
    if readiness["missing_bottlenecks"]:
        lines.append("- 存量覆盖警示：" + "；".join(readiness["missing_bottlenecks"][:3]))

    selected: list[str] = []
    if target_metrics:
        for tm in target_metrics:
            clean_tm, _ = schemas.strip_metric_unit_parens(tm)
            h_tm = schemas.humanize_metric(clean_tm) if clean_tm else tm
            if h_tm and h_tm not in selected:
                selected.append(h_tm)
    for row in readiness["metrics"]:
        if len(selected) >= max_metrics:
            break
        if row["metric"] not in selected:
            selected.append(row["metric"])
    selected = selected[:max_metrics]

    lines.extend(["", "## 2. 指标建模与 RAS 置换审计"])
    if not selected:
        lines.append("- 暂无可用于定量建模的指标数据，已跳过模型拟合。")
    else:
        for m_name in selected:
            res = fit_and_audit_metric(ds, m_name)
            unit_disp = f" ({res['dominant_unit']})" if res.get("dominant_unit") else ""
            dir_label = schemas.METRIC_DIRECTION_LABELS.get(res["direction"], res["direction"])
            if res["procedure_audit_passed"]:
                lines.append(
                    f"- **{res['metric']}{unit_disp}** [{dir_label}]：通过 RAS 审计 "
                    f"（{res['winning_model']}，n={res['n_samples']}/{res['n_papers']}篇，"
                    f"Spearman={res['oof_spearman']:.3f}，NDCG@10={res['oof_ndcg10']:.3f}，"
                    f"MAE={res['oof_mae']:.3g}，置换均值={res['perm_mean_spearman']:.3f}）"
                )
                if res["feature_drivers"]:
                    drv_txt = "、".join(
                        f"{d['feature']}({'+' if d['effect_direction'] == 'positive' else '-' if d['effect_direction'] == 'negative' else '~'}{d['importance']:.2g})"
                        for d in res["feature_drivers"][:6]
                    )
                    lines.append(f"  - 关键驱动因素：{drv_txt}")
                if res["exploration_hints"]:
                    hint_txt = "；".join(
                        f"{h['sample_name']}[{h['material_id']}](pred={h['pred_mean']:.3g}±{h['pred_std']:.2g})"
                        for h in res["exploration_hints"][:3]
                    )
                    lines.append(f"  - 高潜力/高不确定性探索区：{hint_txt}")
            else:
                lines.append(
                    f"- **{res['metric']}{unit_disp}** [{dir_label}]：未通过审计/暂不可建模——"
                    f"{res.get('reason', '已扣留预测')}。"
                )

    footer_lines = [
        "",
        "## 3. 使用边界提示",
        "- 以上定量模型与排序分仅作辅助参考，严禁直接替代机理判断与实验验证；未通过 RAS 审计的指标已显式扣留预测，请优先依据原始文献与对照实验设计方案。",
    ]
    max_body_lines = max(0, 80 - len(footer_lines))
    return "\n".join(lines[:max_body_lines] + footer_lines)


def audit_domain_modeling(
    conn, domain_code: str, *, metric: str = "", max_metrics: int = 5
) -> dict[str, Any]:
    """Run domain ML readiness diagnosis and RAS procedure audits for CLI usage."""
    from . import db

    materials = db.list_confirmed_domain_materials(conn, domain_code)
    ds = extract_domain_modeling_dataset(materials, domain_code=domain_code)
    readiness = _diagnose_from_dataset(ds)
    if metric.strip():
        target_list = [metric.strip()]
    else:
        target_list = [r["metric"] for r in readiness["metrics"][: max(1, max_metrics)]]
    audits = [fit_and_audit_metric(ds, m_name) for m_name in target_list]
    return {
        "domain_code": domain_code,
        "readiness": readiness,
        "audits": audits,
    }
