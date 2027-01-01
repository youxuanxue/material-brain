"""Offline gold-standard replay evaluator, 1-SE regression gate, HITL diff, and RSI digest."""

from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import re
import statistics
import subprocess
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

from . import agent, db, export, schemas

_NON_ALNUM_RE = re.compile(r"[\s\-_/()（）\[\]【】,，.。:：;；·•]+")
_TOKEN_SPLIT_RE = re.compile(r"[^0-9A-Za-z\u4e00-\u9fff]+")
_SUBSCRIPT_TRANS = str.maketrans("₀₁₂₃₄₅₆₇₈₉⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻µ", "01234567890123456789+-μ")
_NUM_UNIT_TOKEN_RE = re.compile(
    r"(?<![0-9a-z])(\d+(?:\.\d+)?)\s*(nm|μm|um|mm|wt%|vol%|phr|ppm|°c)(?![0-9a-z])",
    re.IGNORECASE,
)
_NUM_UNIT_EXACT_RE = re.compile(r"^\d+(?:\.\d+)?(?:nm|μm|mm|wt%|vol%|phr|ppm|°c)$")
_CHEM_TOKEN_RE = re.compile(r"[a-z]+(?:\([a-z0-9]+\)|[0-9a-z])*")
_ZH_SUBSTANCE_RE = re.compile(r"[\u4e00-\u9fff]{2,}")
_STOP_WORDS = frozenset(
    {"the", "and", "for", "with", "of", "in", "on", "to", "by", "as", "nm", "um"}
)
_QUALIFIER_GROUPS: tuple[tuple[str, tuple[str, ...], tuple[str, ...]], ...] = (
    (
        "__bare__",
        ("bare", "pristine", "blank", "control", "unmodified", "uncoated"),
        ("裸", "空白", "原膜", "未涂", "未改性", "对照"),
    ),
    (
        "__powder__",
        ("powder", "powders", "particle", "particles", "nanoparticle", "nanoparticles"),
        ("粉体", "粉末", "颗粒"),
    ),
    (
        "__composite__",
        ("composite", "coated", "coating", "modified"),
        ("复合", "涂覆", "涂层", "改性"),
    ),
    (
        "__sep__",
        ("separator", "separators", "membrane", "membranes", "substrate", "film"),
        ("隔膜", "基膜"),
    ),
)
_QUALIFIER_EN_WORDS = frozenset(w for _, en_words, _ in _QUALIFIER_GROUPS for w in en_words)
_ZH_QUALIFIER_WORDS: tuple[str, ...] = tuple(
    sorted(
        {z for _, _, zh_words in _QUALIFIER_GROUPS for z in zh_words}
        | {"纯", "无", "型", "的", "与", "和"},
        key=len,
        reverse=True,
    )
)
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_DOI_RE = re.compile(r"\b10\.\d{4,9}/[-._;()/:A-Za-z0-9]+\b", re.IGNORECASE)
_DECIMAL_RE = re.compile(r"\b\d+\.\d+\b")

_SPECULATION_OVERRATED_ASSESSMENTS = frozenset({"supported", "supported_limited"})
_SPECULATION_DOWNGRADED_ASSESSMENTS = frozenset(
    {"insufficient_evidence", "unassessed", "mixed_evidence", "refuted"}
)


def _atomic_write_json(path: Path, payload: dict) -> None:
    target = Path(path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    tmp_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, default=_json_default) + "\n",
        encoding="utf-8",
    )
    os.replace(tmp_path, target)


def _json_default(obj: object) -> str:
    if isinstance(obj, datetime):
        if obj.tzinfo is None:
            return obj.replace(tzinfo=UTC).isoformat()
        return obj.isoformat()
    return str(obj)


def _to_iso_ts(val: object) -> str:
    if isinstance(val, datetime):
        if val.tzinfo is None:
            return val.replace(tzinfo=UTC).isoformat()
        return val.astimezone(UTC).isoformat()
    return str(val or "").strip()


def _normalize_chem_text(text: str) -> str:
    return (text or "").translate(_SUBSCRIPT_TRANS)


def _norm_sample_name(name: str) -> str:
    return _NON_ALNUM_RE.sub("", _normalize_chem_text(name or "").strip().lower())


def _extract_sample_tokens(sample: dict) -> set[str]:
    parts: list[str] = [
        str(sample.get("name") or ""),
        str(sample.get("composition") or ""),
    ]
    for ing in sample.get("ingredients") or []:
        if isinstance(ing, dict):
            parts.append(str(ing.get("name") or ""))
            parts.append(str(ing.get("grade") or ""))
    tokens: set[str] = set()
    for raw_part in parts:
        norm_part = _normalize_chem_text(raw_part).lower()
        if not norm_part.strip():
            continue
        for m in _NUM_UNIT_TOKEN_RE.finditer(norm_part):
            unit_norm = "μm" if m.group(2) == "um" else m.group(2)
            tokens.add(f"{m.group(1)}{unit_norm}")
        for m in _CHEM_TOKEN_RE.finditer(norm_part):
            tok = m.group(0)
            if len(tok) >= 2 and tok not in _STOP_WORDS and tok not in _QUALIFIER_EN_WORDS:
                tokens.add(tok)
        word_set = set(_TOKEN_SPLIT_RE.split(norm_part))
        for tag, en_words, zh_substrings in _QUALIFIER_GROUPS:
            if any(w in word_set for w in en_words) or any(z in norm_part for z in zh_substrings):
                tokens.add(tag)
        cleaned_zh = norm_part
        for zh_q in _ZH_QUALIFIER_WORDS:
            if zh_q in cleaned_zh:
                cleaned_zh = cleaned_zh.replace(zh_q, " ")
        for zh_tok in _ZH_SUBSTANCE_RE.findall(cleaned_zh):
            tokens.add(zh_tok)
    return tokens


def _is_num_unit_token(tok: str) -> bool:
    return bool(_NUM_UNIT_EXACT_RE.match(tok))


def _extract_samples_list(doc: dict) -> list[dict]:
    seen: dict[str, dict] = {}
    for unit in doc.get("study_units") or []:
        if not isinstance(unit, dict):
            continue
        for sample in unit.get("samples") or []:
            if not isinstance(sample, dict):
                continue
            sid = str(sample.get("sample_id") or "").strip()
            if not sid:
                continue
            if sid not in seen:
                seen[sid] = sample
    return list(seen.values())


def _extract_ingredients_map(doc: dict) -> dict[tuple[str, str, str, str, int], dict]:
    out: dict[tuple[str, str, str, str, int], dict] = {}
    counts: Counter[tuple[str, str, str, str]] = Counter()
    for sample in _extract_samples_list(doc):
        sid = str(sample.get("sample_id") or "").strip()
        for ing in sample.get("ingredients") or []:
            if not isinstance(ing, dict):
                continue
            base_key = (
                sid,
                str(ing.get("role") or "").strip().lower(),
                str(ing.get("name") or "").strip().lower(),
                str(ing.get("grade") or "").strip().lower(),
            )
            occ = counts[base_key]
            counts[base_key] += 1
            out[(*base_key, occ)] = ing
    return out


def _diff_keyed_dicts(
    before_map: dict,
    after_map: dict,
) -> tuple[dict[str, int], list, list, list]:
    before_keys = set(before_map.keys())
    after_keys = set(after_map.keys())
    added = sorted(after_keys - before_keys, key=str)
    removed = sorted(before_keys - after_keys, key=str)
    modified = [
        k for k in sorted(before_keys & after_keys, key=str) if before_map[k] != after_map[k]
    ]
    return (
        {"added": len(added), "removed": len(removed), "modified": len(modified)},
        added,
        removed,
        modified,
    )


def _index_by_id(items: object, id_field: str) -> dict[str, dict]:
    if not isinstance(items, list):
        return {}
    out: dict[str, dict] = {}
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        key = str(item.get(id_field) or "").strip() or f"__idx_{idx}"
        out[key] = item
    return out


def compute_three_layer_hitl_diff(before: dict | None, after: dict | None) -> dict:
    """Deterministically diff two three_layer_draft dicts and classify structured error_tags."""
    b_doc = before if isinstance(before, dict) else {}
    a_doc = after if isinstance(after, dict) else {}

    b_ts = _index_by_id(b_doc.get("test_systems"), "system_id")
    a_ts = _index_by_id(a_doc.get("test_systems"), "system_id")
    ts_counts, ts_added, _, _ = _diff_keyed_dicts(b_ts, a_ts)

    b_units = _index_by_id(b_doc.get("study_units"), "unit_id")
    a_units = _index_by_id(a_doc.get("study_units"), "unit_id")
    unit_counts, _, _, _ = _diff_keyed_dicts(b_units, a_units)

    b_samples = {str(s.get("sample_id") or "").strip(): s for s in _extract_samples_list(b_doc)}
    a_samples = {str(s.get("sample_id") or "").strip(): s for s in _extract_samples_list(a_doc)}
    sample_counts, _, _, _ = _diff_keyed_dicts(b_samples, a_samples)

    b_ings = _extract_ingredients_map(b_doc)
    a_ings = _extract_ingredients_map(a_doc)
    ing_counts, _, _, _ = _diff_keyed_dicts(b_ings, a_ings)

    b_meas = _index_by_id(b_doc.get("measurements"), "measurement_id")
    a_meas = _index_by_id(a_doc.get("measurements"), "measurement_id")
    meas_counts, meas_added, meas_removed, meas_modified = _diff_keyed_dicts(b_meas, a_meas)

    b_obs = _index_by_id(b_doc.get("observations"), "observation_id")
    a_obs = _index_by_id(a_doc.get("observations"), "observation_id")
    obs_counts, obs_added, _, obs_modified = _diff_keyed_dicts(b_obs, a_obs)

    b_find = _index_by_id(b_doc.get("findings"), "finding_id")
    a_find = _index_by_id(a_doc.get("findings"), "finding_id")
    find_counts, _, _, find_modified = _diff_keyed_dicts(b_find, a_find)

    b_loc = _index_by_id(b_doc.get("locators"), "locator_id")
    a_loc = _index_by_id(a_doc.get("locators"), "locator_id")
    loc_counts, _, _, _ = _diff_keyed_dicts(b_loc, a_loc)

    counts = {
        "test_systems": ts_counts,
        "study_units": unit_counts,
        "samples": sample_counts,
        "ingredients": ing_counts,
        "measurements": meas_counts,
        "observations": obs_counts,
        "findings": find_counts,
        "locators": loc_counts,
    }
    total_changes = sum(c["added"] + c["removed"] + c["modified"] for c in counts.values())

    error_tags: set[str] = set()
    if ts_added:
        error_tags.add("missing_test_system")
    if ing_counts["added"] + ing_counts["removed"] + ing_counts["modified"] > 0:
        error_tags.add("ingredient_fix")
    if obs_added:
        error_tags.add("observation_added")
    if loc_counts["added"] + loc_counts["removed"] + loc_counts["modified"] > 0:
        error_tags.add("locator_fix")

    for mid in meas_modified:
        bm = b_meas[mid]
        am = a_meas[mid]
        _, before_paren_u = schemas.strip_metric_unit_parens(str(bm.get("metric") or ""))
        _, after_paren_u = schemas.strip_metric_unit_parens(str(am.get("metric") or ""))
        if before_paren_u and not after_paren_u:
            error_tags.add("metric_unit_mixed")
        if (
            not str(bm.get("measurement_basis") or "").strip()
            and str(am.get("measurement_basis") or "").strip()
        ):
            error_tags.add("missing_measurement_basis")
        if (
            not str(bm.get("measurement_object") or "").strip()
            and str(am.get("measurement_object") or "").strip()
        ):
            error_tags.add("missing_measurement_object")
        if (
            not str(bm.get("test_system_id") or "").strip()
            and str(am.get("test_system_id") or "").strip()
        ):
            error_tags.add("missing_test_system")
        if any(
            bm.get(f) != am.get(f)
            for f in ("value_text", "value_num", "unit", "uncertainty", "is_approx")
        ):
            error_tags.add("value_fix")
        if (bm.get("locator_ids") or []) != (am.get("locator_ids") or []):
            error_tags.add("locator_fix")

    if meas_added or meas_removed:
        error_tags.add("value_fix")

    for oid in obs_modified:
        if (b_obs[oid].get("locator_ids") or []) != (a_obs[oid].get("locator_ids") or []):
            error_tags.add("locator_fix")

    for fid in find_modified:
        bf = b_find[fid]
        af = a_find[fid]
        if any(bf.get(f) != af.get(f) for f in ("assessment", "evidence_basis", "claim_type")):
            error_tags.add("finding_assessment_fix")
        b_ct = str(bf.get("claim_type") or "").strip()
        a_ct = str(af.get("claim_type") or "").strip()
        b_ass = str(bf.get("assessment") or "").strip()
        a_ass = str(af.get("assessment") or "").strip()
        if (a_ct == "author_speculation" and b_ct != "author_speculation") or (
            a_ct == "author_speculation"
            and b_ass in _SPECULATION_OVERRATED_ASSESSMENTS
            and a_ass in _SPECULATION_DOWNGRADED_ASSESSMENTS
        ):
            error_tags.add("speculation_downgraded")
        if (bf.get("locator_ids") or []) != (af.get("locator_ids") or []):
            error_tags.add("locator_fix")

    top_changed = any(b_doc.get(k) != a_doc.get(k) for k in ("title", "abstract_zh", "source_meta"))
    return {
        "changed": bool(total_changes > 0 or top_changed),
        "total_changes": total_changes,
        "counts": counts,
        "error_tags": sorted(error_tags),
    }


def _has_upgraded_structure(draft: object) -> bool:
    if not isinstance(draft, dict):
        return False
    if isinstance(draft.get("test_systems"), list) and len(draft["test_systems"]) > 0:
        return True
    for sample in _extract_samples_list(draft):
        if isinstance(sample.get("ingredients"), list) and len(sample["ingredients"]) > 0:
            return True
    return False


def freeze_gold_benchmark(
    conn,
    *,
    domain_code: str,
    name: str,
    output_path: Path,
    material_ids: list[str] | None = None,
    from_upgraded: bool = False,
    limit: int = 15,
) -> dict:
    """Freeze confirmed materials in a domain into an atomic, SHA256-fingerprinted gold JSON."""
    dc = str(domain_code or "").strip()
    if not dc:
        raise ValueError("domain_code 不能为空")
    clauses = [
        "m.status = 'confirmed'",
        "m.three_layer_draft IS NOT NULL",
        "EXISTS (SELECT 1 FROM material_domains md "
        "WHERE md.material_id = m.material_id AND md.domain_code = %s)",
    ]
    params: list[object] = [dc]
    if material_ids:
        clean_ids = [str(mid).strip() for mid in material_ids if str(mid).strip()]
        if clean_ids:
            clauses.append("m.material_id = ANY(%s)")
            params.append(clean_ids)

    rows = conn.execute(
        f"""
        SELECT m.material_id, m.title, m.material_type, m.file_sha256,
               m.three_layer_draft, m.confirmed_at, m.updated_at
          FROM materials m
         WHERE {" AND ".join(clauses)}
         ORDER BY m.confirmed_at DESC NULLS LAST, m.updated_at DESC, m.material_id ASC
        """,
        tuple(params),
    ).fetchall()

    selected = [dict(r) for r in rows]
    if from_upgraded:
        selected.sort(key=lambda r: 0 if _has_upgraded_structure(r.get("three_layer_draft")) else 1)
    if limit and int(limit) > 0:
        selected = selected[: int(limit)]

    items = [
        {
            "material_id": r["material_id"],
            "title": r["title"],
            "material_type": r["material_type"],
            "file_sha256": r.get("file_sha256") or "",
            "gold": r["three_layer_draft"],
        }
        for r in selected
    ]
    canonical_for_hash = json.dumps(
        {"domain_code": dc, "items": items},
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    benchmark_sha256 = hashlib.sha256(canonical_for_hash).hexdigest()
    payload = {
        "name": str(name or "").strip() or f"{dc}-gold",
        "domain_code": dc,
        "frozen_at": datetime.now(UTC).isoformat(),
        "benchmark_sha256": benchmark_sha256,
        "item_count": len(items),
        "items": items,
    }
    _atomic_write_json(Path(output_path), payload)
    return payload


def _canonicalize_measurement_value(meas: dict) -> tuple[str, float | None, str, str]:
    raw_metric = str(meas.get("metric") or "").strip()
    clean_metric, extracted_u = schemas.strip_metric_unit_parens(raw_metric)
    canon_metric = schemas.humanize_metric(clean_metric).strip().lower()
    raw_val = str(meas.get("value_text") or "").strip()
    raw_unit = str(meas.get("unit") or "").strip() or extracted_u

    num_val, _ = schemas.parse_numeric_value(raw_val)
    if (
        num_val is None
        and isinstance(meas.get("value_num"), (int, float))
        and not isinstance(meas.get("value_num"), bool)
    ):
        cand_num = float(meas["value_num"])
        if math.isfinite(cand_num):
            num_val = cand_num

    norm_u = export.normalize_unit(raw_unit)
    canon_val, canon_u = export.canonicalize_value_and_unit(num_val, norm_u, metric=canon_metric)
    canon_val, canon_u = export.scale_to_canonical_unit(canon_val, canon_u)
    return canon_metric, canon_val, canon_u, _NON_ALNUM_RE.sub("", raw_val.lower())


def _prf(matched: int, cand_total: int, gold_total: int) -> tuple[float, float, float]:
    if gold_total == 0 and cand_total == 0:
        return 1.0, 1.0, 1.0
    if gold_total == 0:
        return 0.0, 1.0, 0.0
    if cand_total == 0:
        return 0.0, 0.0, 0.0
    precision = matched / cand_total
    recall = matched / gold_total
    f1 = (2.0 * precision * recall / (precision + recall)) if (precision + recall) > 0 else 0.0
    return precision, recall, f1


def _measurement_values_match(
    c_val: float | None,
    c_unit: str,
    c_raw_norm: str,
    c_approx: bool,
    g_val: float | None,
    g_unit: str,
    g_raw_norm: str,
    g_approx: bool,
) -> tuple[bool, float]:
    if c_val is not None and g_val is not None:
        if c_unit and g_unit and c_unit != g_unit:
            return False, float("inf")
        tol = 0.15 if (c_approx or g_approx) else 0.05
        if g_val == 0.0 and c_val == 0.0:
            return True, 0.0
        if g_val == 0.0 or c_val == 0.0:
            diff = abs(c_val - g_val)
            return (diff <= 1e-6), diff
        rel_err = abs(c_val - g_val) / abs(g_val)
        return (rel_err <= tol + 1e-9), rel_err
    if c_val is None and g_val is None:
        if c_raw_norm and c_raw_norm == g_raw_norm:
            return True, 0.0
    return False, float("inf")


def _sample_measurement_overlap(
    c_items: list[tuple[str, float | None, str, str, bool]],
    g_items: list[tuple[str, float | None, str, str, bool]],
) -> tuple[int, float]:
    """Count greedy 1-to-1 matching measurements between two samples regardless of sample name."""
    if not c_items or not g_items:
        return 0, 0.0
    edges: list[tuple[float, int, int]] = []
    for ci, (c_metric, c_val, c_unit, c_raw, c_approx) in enumerate(c_items):
        for gi, (g_metric, g_val, g_unit, g_raw, g_approx) in enumerate(g_items):
            if c_metric != g_metric:
                continue
            ok, err = _measurement_values_match(
                c_val, c_unit, c_raw, c_approx, g_val, g_unit, g_raw, g_approx
            )
            if ok:
                edges.append((err, ci, gi))
    edges.sort(key=lambda x: (x[0], x[1], x[2]))
    used_c: set[int] = set()
    used_g: set[int] = set()
    matched = 0
    for _err, ci, gi in edges:
        if ci in used_c or gi in used_g:
            continue
        used_c.add(ci)
        used_g.add(gi)
        matched += 1
    denom = min(len(c_items), len(g_items))
    return matched, (matched / denom if denom > 0 else 0.0)


def _match_samples(
    cand_samples: list[dict],
    gold_samples: list[dict],
    *,
    cand_measurements: list[dict] | None = None,
    gold_measurements: list[dict] | None = None,
) -> tuple[dict[str, str], int]:
    """Greedy 1-to-1 sample matching with cross-lingual/subscript tokens and measurement fallback."""
    cand_info = [
        (
            str(s.get("sample_id") or "").strip(),
            _norm_sample_name(str(s.get("name") or s.get("sample_id") or "")),
            _extract_sample_tokens(s),
        )
        for s in cand_samples
    ]
    gold_info = [
        (
            str(s.get("sample_id") or "").strip(),
            _norm_sample_name(str(s.get("name") or s.get("sample_id") or "")),
            _extract_sample_tokens(s),
        )
        for s in gold_samples
    ]

    cand_meas_by_sid: dict[str, list[tuple[str, float | None, str, str, bool]]] = {}
    gold_meas_by_sid: dict[str, list[tuple[str, float | None, str, str, bool]]] = {}
    for m in cand_measurements or []:
        if not isinstance(m, dict):
            continue
        sid = str(m.get("sample_id") or "").strip()
        if not sid:
            continue
        metric_key, val, unit, raw_norm = _canonicalize_measurement_value(m)
        is_relaxed = schemas.infer_data_origin(m) == "plot_estimated" or bool(m.get("is_approx"))
        cand_meas_by_sid.setdefault(sid, []).append((metric_key, val, unit, raw_norm, is_relaxed))
    for m in gold_measurements or []:
        if not isinstance(m, dict):
            continue
        sid = str(m.get("sample_id") or "").strip()
        if not sid:
            continue
        metric_key, val, unit, raw_norm = _canonicalize_measurement_value(m)
        is_relaxed = schemas.infer_data_origin(m) == "plot_estimated" or bool(m.get("is_approx"))
        gold_meas_by_sid.setdefault(sid, []).append((metric_key, val, unit, raw_norm, is_relaxed))

    pairs: list[tuple[float, str, str]] = []
    for c_sid, c_name, c_toks in cand_info:
        for g_sid, g_name, g_toks in gold_info:
            # Guard against cross-matching pure powder/particle samples with separator membranes
            c_powder_only = "__powder__" in c_toks and "__sep__" not in c_toks
            g_powder_only = "__powder__" in g_toks and "__sep__" not in g_toks
            c_sep_only = "__sep__" in c_toks and "__powder__" not in c_toks
            g_sep_only = "__sep__" in g_toks and "__powder__" not in g_toks
            role_conflict = (c_powder_only and g_sep_only) or (c_sep_only and g_powder_only)

            name_sim = 0.0
            if c_name and g_name and c_name == g_name:
                name_sim = 1.0
            elif role_conflict:
                continue
            elif (
                c_name
                and g_name
                and min(len(c_name), len(g_name)) >= 3
                and (c_name in g_name or g_name in c_name)
            ):
                name_sim = 0.85
            elif c_toks and g_toks:
                c_sub = {t for t in c_toks if not t.startswith("__")}
                g_sub = {t for t in g_toks if not t.startswith("__")}
                c_num = {t for t in c_sub if _is_num_unit_token(t)}
                g_num = {t for t in g_sub if _is_num_unit_token(t)}
                substance_conflict = bool(c_sub and g_sub and not (c_sub & g_sub))
                num_unit_conflict = bool(c_num and g_num and not (c_num & g_num))
                if not substance_conflict and not num_unit_conflict:
                    inter = len(c_toks & g_toks)
                    union = len(c_toks | g_toks)
                    jaccard = inter / union if union else 0.0
                    if jaccard >= 0.45:
                        name_sim = 0.55 + 0.30 * jaccard

            meas_sim = 0.0
            if cand_meas_by_sid and gold_meas_by_sid:
                c_m = cand_meas_by_sid.get(c_sid) or []
                g_m = gold_meas_by_sid.get(g_sid) or []
                matched_m, overlap_ratio = _sample_measurement_overlap(c_m, g_m)
                if (
                    matched_m >= 2 or (matched_m == 1 and len(c_m) == 1 and len(g_m) == 1)
                ) and overlap_ratio >= 0.4:
                    meas_sim = 0.45 + 0.35 * overlap_ratio

            if name_sim > 0.0 and meas_sim > 0.0:
                sim = min(0.99, max(name_sim, meas_sim) + 0.05)
            else:
                sim = max(name_sim, meas_sim)
            if sim > 0.0:
                pairs.append((sim, c_sid, g_sid))

    pairs.sort(key=lambda x: (-x[0], x[1], x[2]))
    used_cand: set[str] = set()
    used_gold: set[str] = set()
    cand_to_gold: dict[str, str] = {}
    for _sim, c_sid, g_sid in pairs:
        if c_sid in used_cand or g_sid in used_gold:
            continue
        used_cand.add(c_sid)
        used_gold.add(g_sid)
        cand_to_gold[c_sid] = g_sid
    return cand_to_gold, len(cand_to_gold)


def _measurements_match(
    c_item: tuple[str, str, float | None, str, str, bool],
    g_item: tuple[str, str, float | None, str, str, bool],
) -> tuple[bool, float]:
    c_sample_key, c_metric, c_val, c_unit, c_raw_norm, c_approx = c_item
    g_sample_key, g_metric, g_val, g_unit, g_raw_norm, g_approx = g_item
    if c_sample_key != g_sample_key or c_metric != g_metric:
        return False, float("inf")
    return _measurement_values_match(
        c_val, c_unit, c_raw_norm, c_approx, g_val, g_unit, g_raw_norm, g_approx
    )


def _depth_metrics(doc: dict) -> dict[str, int]:
    samples = _extract_samples_list(doc)
    measurements = [m for m in (doc.get("measurements") or []) if isinstance(m, dict)]
    units = [u for u in (doc.get("study_units") or []) if isinstance(u, dict)]
    return {
        "test_systems": len([t for t in (doc.get("test_systems") or []) if isinstance(t, dict)]),
        "ingredients": sum(
            len([i for i in (s.get("ingredients") or []) if isinstance(i, dict)]) for s in samples
        ),
        "value_num": sum(
            1
            for m in measurements
            if isinstance(m.get("value_num"), (int, float))
            and not isinstance(m.get("value_num"), bool)
        ),
        "data_origin": sum(
            1
            for m in measurements
            if str(m.get("data_origin") or "").strip() in schemas.DATA_ORIGIN_VALUES
        ),
        "measurement_object": sum(
            1 for m in measurements if str(m.get("measurement_object") or "").strip()
        ),
        "measurement_basis": sum(
            1 for m in measurements if str(m.get("measurement_basis") or "").strip()
        ),
        "observations": len([o for o in (doc.get("observations") or []) if isinstance(o, dict)]),
        "evidence_profile": sum(
            1
            for u in units
            if isinstance(u.get("evidence_profile"), dict) and bool(u.get("evidence_profile"))
        ),
    }


def _compute_evidence_score(candidate: dict, gold: dict) -> float:
    cand_findings = [f for f in (candidate.get("findings") or []) if isinstance(f, dict)]
    gold_findings = [f for f in (gold.get("findings") or []) if isinstance(f, dict)]
    if not gold_findings and not cand_findings:
        return 1.0
    if not cand_findings:
        return 0.0

    valid_loc_ids = {
        str(loc.get("locator_id") or "").strip()
        for loc in (candidate.get("locators") or [])
        if isinstance(loc, dict)
        and str(loc.get("locator_id") or "").strip()
        and isinstance(loc.get("page"), int)
        and loc["page"] >= 1
    }
    valid_meas_ids = {
        str(m.get("measurement_id") or "").strip()
        for m in (candidate.get("measurements") or [])
        if isinstance(m, dict) and str(m.get("measurement_id") or "").strip()
    }
    valid_obs_ids = {
        str(o.get("observation_id") or "").strip()
        for o in (candidate.get("observations") or [])
        if isinstance(o, dict) and str(o.get("observation_id") or "").strip()
    }
    has_evidence_entities = bool(valid_meas_ids or valid_obs_ids)

    valid_count = 0
    overrated_count = 0
    for f in cand_findings:
        loc_ids = [str(x).strip() for x in (f.get("locator_ids") or []) if str(x).strip()]
        has_loc = any(lid in valid_loc_ids for lid in loc_ids)
        basis = schemas.infer_evidence_basis(f)
        m_ids = [str(x).strip() for x in (f.get("measurement_ids") or []) if str(x).strip()]
        o_ids = [str(x).strip() for x in (f.get("observation_ids") or []) if str(x).strip()]
        if basis == "experimental" and has_evidence_entities:
            has_ev = any(mid in valid_meas_ids for mid in m_ids) or any(
                oid in valid_obs_ids for oid in o_ids
            )
        else:
            has_ev = True
        is_overrated = (
            str(f.get("claim_type") or "").strip() == "author_speculation"
            and str(f.get("assessment") or "").strip() in _SPECULATION_OVERRATED_ASSESSMENTS
        )
        if is_overrated:
            overrated_count += 1
        elif has_loc and has_ev:
            valid_count += 1

    base_rate = valid_count / len(cand_findings)
    penalty = 0.25 * (overrated_count / len(cand_findings))
    return max(0.0, min(1.0, base_rate - penalty))


def score_extraction_against_gold(candidate: dict, gold: dict, *, material_type: str = "") -> dict:
    """Deterministically score a candidate three-layer extraction against a gold reference."""
    cand_doc = candidate if isinstance(candidate, dict) else {}
    gold_doc = gold if isinstance(gold, dict) else {}

    closure_errors = schemas.validate_three_layer(cand_doc)
    diag = schemas.diagnose_step_a_quality(cand_doc, material_type=material_type)
    blocking_errors = list(diag.get("blocking") or [])
    gate_ok = (len(closure_errors) == 0) and (len(blocking_errors) == 0)

    cand_samples = _extract_samples_list(cand_doc)
    gold_samples = _extract_samples_list(gold_doc)
    cand_meas_raw = [m for m in (cand_doc.get("measurements") or []) if isinstance(m, dict)]
    gold_meas_raw = [m for m in (gold_doc.get("measurements") or []) if isinstance(m, dict)]
    cand_to_gold_sid, matched_samples = _match_samples(
        cand_samples,
        gold_samples,
        cand_measurements=cand_meas_raw,
        gold_measurements=gold_meas_raw,
    )
    sample_precision, sample_recall, sample_f1 = _prf(
        matched_samples, len(cand_samples), len(gold_samples)
    )

    cand_sample_name_by_id = {
        str(s.get("sample_id") or "").strip(): _norm_sample_name(
            str(s.get("name") or s.get("sample_id") or "")
        )
        for s in cand_samples
    }
    gold_sample_name_by_id = {
        str(s.get("sample_id") or "").strip(): _norm_sample_name(
            str(s.get("name") or s.get("sample_id") or "")
        )
        for s in gold_samples
    }

    cand_meas_norm: list[tuple[str, str, float | None, str, str, bool]] = []
    for m in cand_meas_raw:
        sid = str(m.get("sample_id") or "").strip()
        mapped_g_sid = cand_to_gold_sid.get(sid)
        s_key = (
            f"g:{mapped_g_sid}"
            if mapped_g_sid
            else f"n:{cand_sample_name_by_id.get(sid, _norm_sample_name(sid))}"
        )
        metric_key, val, unit, raw_norm = _canonicalize_measurement_value(m)
        is_relaxed = schemas.infer_data_origin(m) == "plot_estimated" or bool(m.get("is_approx"))
        cand_meas_norm.append((s_key, metric_key, val, unit, raw_norm, is_relaxed))

    gold_meas_norm: list[tuple[str, str, float | None, str, str, bool]] = []
    matched_gold_sids = set(cand_to_gold_sid.values())
    for m in gold_meas_raw:
        sid = str(m.get("sample_id") or "").strip()
        s_key = (
            f"g:{sid}"
            if sid in matched_gold_sids
            else f"n:{gold_sample_name_by_id.get(sid, _norm_sample_name(sid))}"
        )
        metric_key, val, unit, raw_norm = _canonicalize_measurement_value(m)
        is_relaxed = schemas.infer_data_origin(m) == "plot_estimated" or bool(m.get("is_approx"))
        gold_meas_norm.append((s_key, metric_key, val, unit, raw_norm, is_relaxed))

    meas_edges: list[tuple[float, int, int]] = []
    for ci, c_item in enumerate(cand_meas_norm):
        for gi, g_item in enumerate(gold_meas_norm):
            ok, err = _measurements_match(c_item, g_item)
            if ok:
                meas_edges.append((err, ci, gi))
    meas_edges.sort(key=lambda x: (x[0], x[1], x[2]))
    used_cm: set[int] = set()
    used_gm: set[int] = set()
    matched_meas = 0
    for _err, ci, gi in meas_edges:
        if ci in used_cm or gi in used_gm:
            continue
        used_cm.add(ci)
        used_gm.add(gi)
        matched_meas += 1

    meas_precision, meas_recall, meas_f1 = _prf(
        matched_meas, len(cand_meas_raw), len(gold_meas_raw)
    )

    cand_depth = _depth_metrics(cand_doc)
    gold_depth = _depth_metrics(gold_doc)
    active_ratios = [
        min(1.0, cand_depth[k] / gold_depth[k]) for k in gold_depth if gold_depth[k] > 0
    ]
    depth_score = sum(active_ratios) / len(active_ratios) if active_ratios else 1.0

    evidence_score = _compute_evidence_score(cand_doc, gold_doc)

    raw_score = 0.20 * sample_f1 + 0.35 * meas_f1 + 0.25 * depth_score + 0.20 * evidence_score
    if not gate_ok:
        score = min(0.25, raw_score * 0.25)
    else:
        score = raw_score
    score = round(max(0.0, min(1.0, score)), 6)

    recall_floor_ok = (len(gold_meas_raw) == 0 or meas_recall >= 0.50) and (
        len(gold_samples) == 0 or sample_recall >= 0.50
    )

    return {
        "score": score,
        "gate_ok": gate_ok,
        "recall_floor_ok": recall_floor_ok,
        "closure_errors": closure_errors,
        "blocking_errors": blocking_errors,
        "sample_f1": round(sample_f1, 6),
        "sample_precision": round(sample_precision, 6),
        "sample_recall": round(sample_recall, 6),
        "measurement_f1": round(meas_f1, 6),
        "measurement_precision": round(meas_precision, 6),
        "measurement_recall": round(meas_recall, 6),
        "depth_score": round(depth_score, 6),
        "evidence_score": round(evidence_score, 6),
        "gold_counts": {
            "samples": len(gold_samples),
            "measurements": len(gold_meas_raw),
        },
        "candidate_counts": {
            "samples": len(cand_samples),
            "measurements": len(cand_meas_raw),
        },
    }


def compare_paired_runs(candidate_run: dict, baseline_run: dict) -> dict:
    """Compare paired replay runs using no-gate-lost, recall-floor, and 1-SE regression gates."""
    cand_items = {
        str(it.get("material_id") or ""): it
        for it in (candidate_run.get("items") or [])
        if isinstance(it, dict) and str(it.get("material_id") or "")
    }
    base_items = {
        str(it.get("material_id") or ""): it
        for it in (baseline_run.get("items") or [])
        if isinstance(it, dict) and str(it.get("material_id") or "")
    }
    shared_ids = sorted(set(cand_items.keys()) & set(base_items.keys()))
    if not shared_ids:
        return {
            "verdict": "reject",
            "reasons": ["no_shared_materials"],
            "n": 0,
            "mean_delta": 0.0,
            "se": 0.0,
            "gates": {
                "no_gate_lost": False,
                "recall_floor_kept": False,
                "one_se_pass": False,
            },
            "dimension_deltas": {},
            "cost_usd_delta": 0.0,
            "input_tokens_delta": 0,
            "output_tokens_delta": 0,
            "duration_ms_delta": 0,
            "paired_items": [],
        }

    deltas: list[float] = []
    paired_items: list[dict] = []
    no_gate_lost = True
    recall_floor_item_kept = True

    dim_keys = (
        "score",
        "sample_f1",
        "measurement_f1",
        "measurement_recall",
        "depth_score",
        "evidence_score",
    )
    cand_dim_sums = {k: 0.0 for k in dim_keys}
    base_dim_sums = {k: 0.0 for k in dim_keys}
    cand_cost = 0.0
    base_cost = 0.0
    cand_in_tok = 0
    base_in_tok = 0
    cand_out_tok = 0
    base_out_tok = 0
    cand_dur = 0
    base_dur = 0

    for mid in shared_ids:
        c = cand_items[mid]
        b = base_items[mid]
        delta = float(c.get("score") or 0.0) - float(b.get("score") or 0.0)
        deltas.append(delta)
        if bool(b.get("gate_ok")) and not bool(c.get("gate_ok")):
            no_gate_lost = False
        if bool(b.get("recall_floor_ok")) and not bool(c.get("recall_floor_ok")):
            recall_floor_item_kept = False
        for k in dim_keys:
            cand_dim_sums[k] += float(c.get(k) or 0.0)
            base_dim_sums[k] += float(b.get(k) or 0.0)
        cand_cost += float(c.get("cost_usd") or 0.0)
        base_cost += float(b.get("cost_usd") or 0.0)
        cand_in_tok += int(c.get("input_tokens") or 0)
        base_in_tok += int(b.get("input_tokens") or 0)
        cand_out_tok += int(c.get("output_tokens") or 0)
        base_out_tok += int(b.get("output_tokens") or 0)
        cand_dur += int(c.get("duration_ms") or 0)
        base_dur += int(b.get("duration_ms") or 0)
        paired_items.append(
            {
                "material_id": mid,
                "baseline_score": round(float(b.get("score") or 0.0), 6),
                "candidate_score": round(float(c.get("score") or 0.0), 6),
                "delta": round(delta, 6),
                "baseline_gate_ok": bool(b.get("gate_ok")),
                "candidate_gate_ok": bool(c.get("gate_ok")),
                "baseline_recall_floor_ok": bool(b.get("recall_floor_ok")),
                "candidate_recall_floor_ok": bool(c.get("recall_floor_ok")),
            }
        )

    n = len(deltas)
    mean_delta = sum(deltas) / n
    if n == 1:
        se = 0.0
        one_se_pass = mean_delta > 0.02
    else:
        se = statistics.stdev(deltas) / math.sqrt(n)
        one_se_pass = (mean_delta > se) and (mean_delta > 0.0)

    mean_meas_recall_delta = (
        cand_dim_sums["measurement_recall"] - base_dim_sums["measurement_recall"]
    ) / n
    recall_floor_kept = recall_floor_item_kept and (mean_meas_recall_delta >= -0.03 - 1e-9)

    reasons: list[str] = []
    if not no_gate_lost:
        reasons.append("gate_regression_detected")
    if not recall_floor_kept:
        if not recall_floor_item_kept:
            reasons.append("recall_floor_lost_on_item")
        if mean_meas_recall_delta < -0.03 - 1e-9:
            reasons.append(f"mean_measurement_recall_drop_exceeded({mean_meas_recall_delta:.4f})")
    if not one_se_pass:
        if n == 1:
            reasons.append(f"single_item_delta_below_threshold({mean_delta:.4f}<=0.02)")
        else:
            reasons.append(f"one_se_not_met(mean_delta={mean_delta:.4f},se={se:.4f})")

    verdict = "pass" if (no_gate_lost and recall_floor_kept and one_se_pass) else "reject"
    dimension_deltas = {k: round((cand_dim_sums[k] - base_dim_sums[k]) / n, 6) for k in dim_keys}
    return {
        "verdict": verdict,
        "reasons": reasons,
        "n": n,
        "mean_delta": round(mean_delta, 6),
        "se": round(se, 6),
        "gates": {
            "no_gate_lost": no_gate_lost,
            "recall_floor_kept": recall_floor_kept,
            "one_se_pass": one_se_pass,
        },
        "dimension_deltas": dimension_deltas,
        "cost_usd_delta": round(cand_cost - base_cost, 6),
        "input_tokens_delta": cand_in_tok - base_in_tok,
        "output_tokens_delta": cand_out_tok - base_out_tok,
        "duration_ms_delta": cand_dur - base_dur,
        "paired_items": paired_items,
    }


def check_answer_guard(
    text: str, *, gold_benchmark: dict | None = None, max_chars: int = 2000
) -> dict:
    """Static anti-memorization guard scanning prompt/rule text for benchmark leakage."""
    content = str(text or "")
    violations: list[dict[str, str]] = []

    if len(content) > max_chars:
        violations.append(
            {
                "code": "max_chars_exceeded",
                "detail": f"文本长度 {len(content)} 超过上限 {max_chars}",
            }
        )

    if _URL_RE.search(content):
        violations.append({"code": "url_detected", "detail": "检测到 URL（禁止硬编码外部链接）"})
    if _DOI_RE.search(content):
        violations.append(
            {"code": "doi_detected", "detail": "检测到 DOI（禁止硬编码特定文献标识）"}
        )

    decimal_count = len(_DECIMAL_RE.findall(content))
    if decimal_count > 40:
        violations.append(
            {
                "code": "dense_numeric_table",
                "detail": f"检测到 {decimal_count} 个小数（> 40），疑似硬编码数值表",
            }
        )

    if isinstance(gold_benchmark, dict):
        content_low = content.lower()
        seen_titles: set[str] = set()
        seen_dois: set[str] = set()
        seen_samples: set[str] = set()
        for item in gold_benchmark.get("items") or []:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "").strip()
            if len(title) >= 5 and title.lower() not in seen_titles:
                seen_titles.add(title.lower())
                if title.lower() in content_low:
                    violations.append(
                        {"code": "gold_title_leaked", "detail": f"命中金标准标题: {title[:60]}"}
                    )
            gold = item.get("gold") if isinstance(item.get("gold"), dict) else {}
            meta = gold.get("source_meta") if isinstance(gold.get("source_meta"), dict) else {}
            for meta_title_key in ("original_title",):
                mt = str(meta.get(meta_title_key) or "").strip()
                if len(mt) >= 5 and mt.lower() not in seen_titles:
                    seen_titles.add(mt.lower())
                    if mt.lower() in content_low:
                        violations.append(
                            {
                                "code": "gold_title_leaked",
                                "detail": f"命中金标准原文标题: {mt[:60]}",
                            }
                        )
            doi = str(meta.get("doi") or "").strip()
            if len(doi) >= 5 and doi.lower() not in seen_dois:
                seen_dois.add(doi.lower())
                if doi.lower() in content_low:
                    violations.append(
                        {"code": "gold_doi_leaked", "detail": f"命中金标准 DOI: {doi}"}
                    )
            for sample in _extract_samples_list(gold):
                sname = str(sample.get("name") or "").strip()
                if len(sname) >= 5 and sname.lower() not in seen_samples:
                    seen_samples.add(sname.lower())
                    if sname.lower() in content_low:
                        violations.append(
                            {
                                "code": "gold_sample_name_leaked",
                                "detail": f"命中金标准样品名: {sname}",
                            }
                        )

    return {
        "ok": len(violations) == 0,
        "violations": violations,
        "stats": {
            "char_count": len(content),
            "decimal_count": decimal_count,
        },
    }


def _apply_model_override_in_memory(settings: dict, model_override: str) -> dict:
    updated = copy.deepcopy(settings)
    m = model_override.strip()
    if not m:
        return updated
    updated["model"] = m
    for ep in updated.get("endpoints") or []:
        if isinstance(ep, dict) and ep.get("enabled"):
            ep["model"] = m
    profiles = updated.get("agent_profiles")
    if isinstance(profiles, dict):
        for prof in profiles.values():
            if isinstance(prof, dict):
                prof["model_override"] = ""
    return updated


def run_eval_replay(
    conn,
    benchmark_path: Path,
    *,
    output_path: Path | None = None,
    baseline_path: Path | None = None,
    extract_mode: str | None = None,
    refine_mode: str = "fast",
    model_override: str | None = None,
    dry_run: bool = False,
    runner=None,
) -> dict:
    """Replay a frozen gold benchmark read-only against DB materials (NEVER writes materials)."""
    bench_file = Path(benchmark_path).expanduser()
    benchmark = json.loads(bench_file.read_text(encoding="utf-8"))
    bench_items = benchmark.get("items") or []

    base_settings = None if dry_run else db.load_model_settings(conn, include_secret=True)
    if base_settings is not None and model_override:
        base_settings = _apply_model_override_in_memory(base_settings, model_override)

    run_items: list[dict] = []
    total_cost_usd = 0.0
    total_input_tokens = 0
    total_output_tokens = 0
    total_cache_read_tokens = 0
    total_duration_ms = 0
    total_auto_refined_rounds = 0

    for item in bench_items:
        mid = str(item["material_id"])
        mat_type = str(item.get("material_type") or "")
        gold = item.get("gold") or {}
        material = db.get_material(conn, mid, include_bytes=not dry_run)

        error_msg = ""
        cost_usd = 0.0
        input_tokens = 0
        output_tokens = 0
        cache_read_tokens = 0
        duration_ms = 0
        auto_refined_rounds = 0

        if dry_run:
            candidate_draft = material.get("three_layer_draft") or {}
            audit_rep = material.get("audit_report") or {}
            auto_refined_rounds = int(audit_rep.get("auto_refined_rounds") or 0)
        else:
            domain_info = db.get_domain(conn, material["domain_code"])
            run_opts: dict[str, object] = {"refine_mode": refine_mode}
            if extract_mode:
                run_opts["extract_mode"] = extract_mode
            item_provenances: list[dict] = []
            t0 = time.monotonic()
            try:
                candidate_draft, audit_rep, _provs = agent.run_material_pipeline(
                    material,
                    domain_info,
                    copy.deepcopy(base_settings),
                    run_options=run_opts,
                    runner=runner or agent.invoke_claude_sandbox,
                    provenance_sink=item_provenances,
                )
                auto_refined_rounds = int((audit_rep or {}).get("auto_refined_rounds") or 0)
            except Exception as exc:
                candidate_draft = {}
                error_msg = str(exc)
            duration_ms = int((time.monotonic() - t0) * 1000)
            for p in item_provenances:
                if not isinstance(p, dict):
                    continue
                raw_cost = (
                    p.get("total_cost_usd")
                    if p.get("total_cost_usd") is not None
                    else p.get("cost_usd")
                )
                if (
                    isinstance(raw_cost, (int, float))
                    and not isinstance(raw_cost, bool)
                    and math.isfinite(float(raw_cost))
                ):
                    cost_usd += float(raw_cost)
                usage = p.get("usage") if isinstance(p.get("usage"), dict) else {}
                raw_in = usage.get("input_tokens")
                raw_out = usage.get("output_tokens")
                raw_cache = usage.get("cache_read_input_tokens")
                if isinstance(raw_in, int) and not isinstance(raw_in, bool):
                    input_tokens += raw_in
                if isinstance(raw_out, int) and not isinstance(raw_out, bool):
                    output_tokens += raw_out
                if isinstance(raw_cache, int) and not isinstance(raw_cache, bool):
                    cache_read_tokens += raw_cache

        scored = score_extraction_against_gold(
            candidate_draft, gold, material_type=mat_type or material.get("material_type", "")
        )
        scored.update(
            {
                "material_id": mid,
                "title": item.get("title") or material.get("title") or "",
                "cost_usd": round(cost_usd, 6),
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "cache_read_tokens": cache_read_tokens,
                "duration_ms": duration_ms,
                "auto_refined_rounds": auto_refined_rounds,
                **({"error": error_msg} if error_msg else {}),
            }
        )
        run_items.append(scored)
        total_cost_usd += cost_usd
        total_input_tokens += input_tokens
        total_output_tokens += output_tokens
        total_cache_read_tokens += cache_read_tokens
        total_duration_ms += duration_ms
        total_auto_refined_rounds += auto_refined_rounds

    n = len(run_items)
    summary = {
        "item_count": n,
        "mean_score": round(sum(it["score"] for it in run_items) / n, 6) if n else 0.0,
        "gate_pass_rate": round(sum(1 for it in run_items if it["gate_ok"]) / n, 6) if n else 0.0,
        "recall_floor_pass_rate": (
            round(sum(1 for it in run_items if it["recall_floor_ok"]) / n, 6) if n else 0.0
        ),
        "mean_sample_f1": round(sum(it["sample_f1"] for it in run_items) / n, 6) if n else 0.0,
        "mean_measurement_f1": (
            round(sum(it["measurement_f1"] for it in run_items) / n, 6) if n else 0.0
        ),
        "mean_measurement_recall": (
            round(sum(it["measurement_recall"] for it in run_items) / n, 6) if n else 0.0
        ),
        "mean_depth_score": round(sum(it["depth_score"] for it in run_items) / n, 6) if n else 0.0,
        "mean_evidence_score": (
            round(sum(it["evidence_score"] for it in run_items) / n, 6) if n else 0.0
        ),
        "total_cost_usd": round(total_cost_usd, 6),
        "total_input_tokens": total_input_tokens,
        "total_output_tokens": total_output_tokens,
        "total_cache_read_tokens": total_cache_read_tokens,
        "total_duration_ms": total_duration_ms,
        "total_auto_refined_rounds": total_auto_refined_rounds,
    }

    result: dict[str, object] = {
        "benchmark_name": benchmark.get("name", ""),
        "domain_code": benchmark.get("domain_code", ""),
        "benchmark_sha256": benchmark.get("benchmark_sha256", ""),
        "executed_at": datetime.now(UTC).isoformat(),
        "dry_run": bool(dry_run),
        "extract_mode": extract_mode,
        "refine_mode": refine_mode,
        "model_override": model_override or "",
        "summary": summary,
        "items": run_items,
    }

    if baseline_path is not None:
        base_data = json.loads(Path(baseline_path).expanduser().read_text(encoding="utf-8"))
        result["comparison"] = compare_paired_runs(result, base_data)

    if output_path is not None:
        _atomic_write_json(Path(output_path), result)
    return result


def _query_open_rsi_prs(repo_dir: Path | None = None) -> tuple[list[dict], str]:
    """Query open [RSI] pull requests via gh CLI, returning (prs, error_message)."""
    try:
        proc = subprocess.run(
            [
                "gh",
                "pr",
                "list",
                "--state",
                "open",
                "--json",
                "number,title,url,headRefName,createdAt",
            ],
            cwd=str(repo_dir) if repo_dir else None,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
            return [], f"gh pr list failed: {err[:200]}"
        if not proc.stdout.strip():
            return [], ""
        raw_prs = json.loads(proc.stdout)
        if not isinstance(raw_prs, list):
            return [], "gh pr list returned non-list JSON"
        prs = [
            pr
            for pr in raw_prs
            if isinstance(pr, dict)
            and (
                "[rsi]" in str(pr.get("title") or "").lower()
                or str(pr.get("headRefName") or "").startswith("rsi/")
            )
        ]
        return prs, ""
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
        return [], f"gh pr list error: {exc}"


def find_open_rsi_prs(repo_dir: Path | None = None) -> list[dict]:
    """Return open [RSI] pull requests via gh CLI; returns [] when unavailable."""
    prs, _err = _query_open_rsi_prs(repo_dir=repo_dir)
    return prs


def _load_rsi_state(state_path: Path | None) -> dict:
    if state_path is None:
        return {}
    p = Path(state_path).expanduser()
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"RSI 水位线状态文件损坏: {p}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"RSI 水位线状态文件格式无效（非 JSON 对象）: {p}")
    return data


def mark_rsi_processed(
    state_path: Path,
    *,
    watermark_ts: str,
    status: str,
    pr_url: str = "",
    metrics: dict | None = None,
) -> dict:
    """Persist RSI processing watermark and rolling history atomically."""
    p = Path(state_path).expanduser()
    state = _load_rsi_state(p)
    history = list(state.get("history") or [])
    now_iso = datetime.now(UTC).isoformat()
    entry = {
        "watermark_ts": str(watermark_ts or "").strip() or now_iso,
        "status": str(status or "clean_skip").strip(),
        "pr_url": str(pr_url or "").strip(),
        "metrics": metrics if isinstance(metrics, dict) else {},
        "recorded_at": now_iso,
    }
    history.append(entry)
    state.update(
        {
            "watermark_ts": entry["watermark_ts"],
            "last_status": entry["status"],
            "last_pr_url": entry["pr_url"],
            "updated_at": now_iso,
            "history": history[-20:],
        }
    )
    _atomic_write_json(p, state)
    return state


def build_comprehension_digest(
    conn,
    *,
    domain_code: str = "",
    state_path: Path | None = None,
    open_rsi_prs: list[dict] | None = None,
) -> dict:
    """Aggregate unprocessed HITL diffs, failed runs, blocking diagnostics, and chronic auto-refine."""
    state = _load_rsi_state(state_path)
    since_ts = state.get("watermark_ts") or None
    history = list(state.get("history") or [])

    revisions = db.list_hitl_revisions(
        conn, domain_code=domain_code, target_kind="material", since_ts=since_ts, limit=200
    )
    action_counts: Counter[str] = Counter()
    tag_counts: Counter[str] = Counter()
    observed_ts: list[str] = []

    serialized_revisions: list[dict] = []
    for rev in revisions:
        ts_str = _to_iso_ts(rev.get("created_at"))
        if ts_str:
            observed_ts.append(ts_str)
        action_counts[str(rev.get("action_type") or "")] += 1
        diff_summary = rev.get("diff_summary") if isinstance(rev.get("diff_summary"), dict) else {}
        for tag in diff_summary.get("error_tags") or []:
            tag_counts[str(tag)] += 1
        serialized_revisions.append(
            {
                "revision_event_id": rev["revision_event_id"],
                "target_id": rev["target_id"],
                "domain_code": rev["domain_code"],
                "action_type": rev["action_type"],
                "instruction": rev.get("instruction") or "",
                "error_tags": list(diff_summary.get("error_tags") or []),
                "total_changes": int(diff_summary.get("total_changes") or 0),
                "actor": rev.get("actor") or "",
                "created_at": ts_str,
            }
        )

    # Failed / timed-out material_extract agent_runs since watermark
    run_clauses = ["ar.target_kind = 'material_extract'", "ar.state = 'failed'"]
    run_params: list[object] = []
    if domain_code:
        run_clauses.append(
            "EXISTS (SELECT 1 FROM material_domains md "
            "WHERE md.material_id = m.material_id AND md.domain_code = %s)"
        )
        run_params.append(domain_code.strip())
    if since_ts:
        run_clauses.append("COALESCE(ar.completed_at, ar.started_at) > %s")
        run_params.append(since_ts)
    failed_rows = conn.execute(
        f"""
        SELECT ar.run_id, ar.target_id, m.domain_code, ar.error_code, ar.error_message,
               COALESCE(ar.completed_at, ar.started_at) AS event_ts
          FROM agent_runs ar
          JOIN materials m ON m.material_id = ar.target_id
         WHERE {" AND ".join(run_clauses)}
         ORDER BY COALESCE(ar.completed_at, ar.started_at) DESC
         LIMIT 200
        """,
        tuple(run_params),
    ).fetchall()
    failed_runs: list[dict] = []
    for r in failed_rows:
        ts_str = _to_iso_ts(r.get("event_ts"))
        if ts_str:
            observed_ts.append(ts_str)
        failed_runs.append(
            {
                "run_id": r["run_id"],
                "material_id": r["target_id"],
                "domain_code": r["domain_code"],
                "error_code": r["error_code"] or "",
                "error_message": r["error_message"] or "",
                "event_ts": ts_str,
            }
        )

    # Materials updated since watermark with blocking diagnostics or auto_refined_rounds >= 1
    mat_clauses = ["m.status <> 'deleted'", "m.audit_report IS NOT NULL"]
    mat_params: list[object] = []
    if domain_code:
        mat_clauses.append(
            "EXISTS (SELECT 1 FROM material_domains md "
            "WHERE md.material_id = m.material_id AND md.domain_code = %s)"
        )
        mat_params.append(domain_code.strip())
    if since_ts:
        mat_clauses.append("m.updated_at > %s")
        mat_params.append(since_ts)
    mat_rows = conn.execute(
        f"""
        SELECT m.material_id, m.domain_code, m.title, m.status, m.audit_report, m.updated_at
          FROM materials m
         WHERE {" AND ".join(mat_clauses)}
         ORDER BY m.updated_at DESC
         LIMIT 200
        """,
        tuple(mat_params),
    ).fetchall()

    blocking_materials: list[dict] = []
    auto_refined_materials: list[dict] = []
    for r in mat_rows:
        ts_str = _to_iso_ts(r.get("updated_at"))
        if ts_str:
            observed_ts.append(ts_str)
        audit = r["audit_report"] if isinstance(r["audit_report"], dict) else {}
        diag = (
            audit.get("step_a_diagnostics")
            if isinstance(audit.get("step_a_diagnostics"), dict)
            else {}
        )
        blocking = list(diag.get("blocking") or [])
        if blocking:
            blocking_materials.append(
                {
                    "material_id": r["material_id"],
                    "domain_code": r["domain_code"],
                    "title": r["title"],
                    "blocking": blocking,
                    "updated_at": ts_str,
                }
            )
        refined_rounds = int(audit.get("auto_refined_rounds") or 0)
        if refined_rounds >= 1:
            auto_refined_materials.append(
                {
                    "material_id": r["material_id"],
                    "domain_code": r["domain_code"],
                    "title": r["title"],
                    "auto_refined_rounds": refined_rounds,
                    "updated_at": ts_str,
                }
            )

    auto_refined_count = len(auto_refined_materials)
    recent_two_had_refine = len(history) >= 2 and all(
        int((h.get("metrics") or {}).get("auto_refined_count") or 0) >= 1 for h in history[-2:]
    )
    high_freq_in_window = auto_refined_count >= 3 or (
        len(mat_rows) >= 2
        and auto_refined_count >= 2
        and (auto_refined_count / len(mat_rows)) >= 0.5
    )
    chronic_refine_regression = bool(
        high_freq_in_window or (auto_refined_count >= 1 and recent_two_had_refine)
    )

    if open_rsi_prs is not None:
        prs = list(open_rsi_prs)
        pr_check_err = ""
    else:
        prs, pr_check_err = _query_open_rsi_prs()
    blocked_by_open_pr = len(prs) > 0
    needs_rsi = bool(
        serialized_revisions or failed_runs or blocking_materials or chronic_refine_regression
    )
    next_watermark_ts = (
        max(observed_ts) if observed_ts else (since_ts or datetime.now(UTC).isoformat())
    )

    return {
        "domain_code": domain_code.strip(),
        "since_ts": since_ts,
        "next_watermark_ts": next_watermark_ts,
        "hitl_revision_count": len(serialized_revisions),
        "hitl_by_action": dict(action_counts),
        "hitl_error_tags": dict(tag_counts),
        "hitl_revisions": serialized_revisions,
        "failed_run_count": len(failed_runs),
        "failed_runs": failed_runs,
        "blocking_material_count": len(blocking_materials),
        "blocking_materials": blocking_materials,
        "auto_refined_count": auto_refined_count,
        "auto_refined_materials": auto_refined_materials,
        "chronic_refine_regression": chronic_refine_regression,
        "open_rsi_prs": prs,
        "open_pr_check_error": pr_check_err,
        "blocked_by_open_pr": blocked_by_open_pr,
        "needs_rsi": needs_rsi,
    }
