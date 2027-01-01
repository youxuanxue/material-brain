"""Behavior tests for offline gold replay, 1-SE gate, HITL diff capture, CLI, and RSI digest."""

from __future__ import annotations

import copy
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from material_brain import __main__ as cli_main
from material_brain import db, eval_replay, web


def _pg_bin(name: str) -> str | None:
    prefixes: list[Path] = [
        Path("/opt/homebrew/opt/postgresql@16/bin"),
        Path("/usr/local/opt/postgresql@16/bin"),
    ]
    pg_linux = Path("/usr/lib/postgresql")
    if pg_linux.is_dir():
        prefixes.extend(sorted(pg_linux.glob("*/bin"), reverse=True))
    for prefix in prefixes:
        candidate = prefix / name
        if candidate.is_file():
            return str(candidate)
    return shutil.which(name)


@pytest.fixture()
def temp_pg(tmp_path: Path, monkeypatch):
    initdb = _pg_bin("initdb")
    pg_ctl = _pg_bin("pg_ctl")
    if not initdb or not pg_ctl:
        if os.environ.get("CI"):
            pytest.fail("CI 环境缺少 PostgreSQL initdb/pg_ctl 二进制")
        pytest.skip("PostgreSQL binaries not installed")

    data_dir = tmp_path / "pgdata"
    with tempfile.TemporaryDirectory(prefix="mb-pg-rsi-", dir="/tmp") as sock_root:
        sock_dir = Path(sock_root)
        subprocess.run(
            [
                initdb,
                "-D",
                str(data_dir),
                "-A",
                "trust",
                "-U",
                "postgres",
                "--encoding=UTF8",
                "--no-locale",
            ],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            [
                pg_ctl,
                "-D",
                str(data_dir),
                "-l",
                str(tmp_path / "pg.log"),
                "-o",
                f"-k {sock_dir} -c listen_addresses=",
                "start",
            ],
            check=True,
            capture_output=True,
        )
        dsn = f"host={sock_dir} dbname=postgres user=postgres"
        monkeypatch.setenv("MATERIALSPACE_DSN", dsn)
        try:
            with db.connect() as conn:
                db.init_schema(conn)
                db.upsert_account(conn, "tester", "secret-pass")
                conn.commit()
            yield dsn
        finally:
            subprocess.run(
                [pg_ctl, "-D", str(data_dir), "-m", "immediate", "stop"],
                check=False,
                capture_output=True,
            )


def _sample_gold_doc() -> dict:
    return {
        "title": "Al2O3 涂覆 PE 隔膜热稳定与电化学性能",
        "abstract_zh": "研究 Al2O3 涂覆对 PE 隔膜离子电导率与热收缩的影响。",
        "source_meta": {
            "original_title": "Alumina Coated PE Separator for High-Safety Lithium Batteries",
            "doi": "10.1016/j.jpowsour.2025.012345",
            "year": "2025",
            "venue": "Journal of Power Sources",
        },
        "test_systems": [
            {
                "system_id": "ts1",
                "name": "SS|Sep|SS 离子电导率池",
                "system_type": "ionic_conductivity_cell",
                "cathode": "SS",
                "anode": "SS",
                "electrolyte": "1M LiPF6 EC/DMC",
                "test_conditions": "25°C, EIS",
                "missing_info": "",
            }
        ],
        "study_units": [
            {
                "unit_id": "u1",
                "ordinal": 1,
                "question": "Al2O3 涂层如何改善隔膜热收缩与离子电导率？",
                "design": "对比 Bare PE 与 PE-Al2O3-4um。",
                "summary": "涂层将热收缩降至 0%，电导率提升至 1.2 mS/cm。",
                "limit_text": "测试温度 150°C",
                "confounders": "",
                "missing_params": [],
                "evidence_profile": {
                    "control_adequacy": "complete",
                    "repeatability": "replicated_with_error",
                    "variable_control": "single_variable",
                },
                "samples": [
                    {
                        "sample_id": "s1",
                        "name": "Bare PE",
                        "role": "control",
                        "composition": "16 um PE 基膜",
                        "ingredients": [
                            {
                                "name": "PE",
                                "role": "基膜",
                                "amount_text": "16",
                                "unit": "μm",
                                "is_variable": False,
                            }
                        ],
                    },
                    {
                        "sample_id": "s2",
                        "name": "PE-Al2O3-4um",
                        "role": "experimental",
                        "composition": "16 um PE + 4 um Al2O3 涂层",
                        "ingredients": [
                            {
                                "name": "PE",
                                "role": "基膜",
                                "amount_text": "16",
                                "unit": "μm",
                                "is_variable": False,
                            },
                            {
                                "name": "Al2O3",
                                "role": "功能填料",
                                "amount_text": "4",
                                "unit": "μm",
                                "is_variable": True,
                            },
                        ],
                    },
                ],
            }
        ],
        "measurements": [
            {
                "measurement_id": "m1",
                "unit_id": "u1",
                "sample_id": "s2",
                "metric": "离子电导率",
                "value_text": "1.2",
                "value_num": 1.2,
                "unit": "mS/cm",
                "conditions": "25°C",
                "baseline_delta": "+0.4 mS/cm vs Bare PE",
                "data_origin": "table_measured",
                "measurement_object": "composite_separator",
                "measurement_basis": "EIS 体积电导",
                "test_system_id": "ts1",
                "metric_direction": "higher_is_better",
                "locator_ids": ["l1"],
            },
            {
                "measurement_id": "m2",
                "unit_id": "u1",
                "sample_id": "s2",
                "metric": "热收缩率",
                "value_text": "0",
                "value_num": 0.0,
                "unit": "%",
                "conditions": "150°C, 1 h",
                "baseline_delta": "-35% vs Bare PE",
                "data_origin": "table_measured",
                "measurement_object": "composite_separator",
                "measurement_basis": "area_based, 150°C 1h",
                "metric_direction": "lower_is_better",
                "locator_ids": ["l1"],
            },
            {
                "measurement_id": "m3",
                "unit_id": "u1",
                "sample_id": "s1",
                "metric": "热收缩率",
                "value_text": "35",
                "value_num": 35.0,
                "unit": "%",
                "conditions": "150°C, 1 h",
                "baseline_delta": "",
                "data_origin": "plot_estimated",
                "is_approx": True,
                "measurement_object": "substrate",
                "measurement_basis": "area_based, 150°C 1h",
                "metric_direction": "lower_is_better",
                "locator_ids": ["l1"],
            },
        ],
        "observations": [
            {
                "observation_id": "OBS01",
                "unit_id": "u1",
                "sample_ids": ["s2"],
                "method": "FE-SEM",
                "observation_object": "coating_layer",
                "summary": "纳米 Al2O3 颗粒均匀覆盖 PE 表面且保持贯通微孔。",
                "conditions": "表面形貌",
                "locator_ids": ["l1"],
            }
        ],
        "findings": [
            {
                "finding_id": "f1",
                "unit_id": "u1",
                "relation_to_l1": "supports",
                "statement": "4 μm Al2O3 涂层使复合隔膜在 150°C 下实现零热收缩并提升离子电导率。",
                "conditions": "150°C, 1 h; 25°C EIS",
                "assessment": "supported",
                "evidence_basis": "experimental",
                "claim_type": "experimental_finding",
                "assessment_rationale": "表格与 SEM 表征双重支撑",
                "measurement_ids": ["m1", "m2"],
                "observation_ids": ["OBS01"],
                "locator_ids": ["l1"],
            }
        ],
        "locators": [
            {
                "locator_id": "l1",
                "page": 3,
                "section": "3.2 Thermal and Ionic Properties",
                "quote": "PE-Al2O3-4um exhibited 1.2 mS cm-1 conductivity and 0% shrinkage at 150 C.",
                "evidence_role": "supports",
            }
        ],
    }


def test_score_unit_conversion_tolerance_and_zero_safety():
    gold = _sample_gold_doc()
    cand = copy.deepcopy(gold)
    # 1.2 mS/cm == 0.0012 S/cm (within 5% tolerance after unit conversion)
    cand["measurements"][0]["value_text"] = "0.00122"
    cand["measurements"][0]["value_num"] = 0.00122
    cand["measurements"][0]["unit"] = "S cm^-1"
    # Zero value matches zero value safely
    cand["measurements"][1]["value_text"] = "0.0"
    cand["measurements"][1]["value_num"] = 0.0
    # plot_estimated / is_approx allows up to 15% error: 35 -> 39 (+11.4%)
    cand["measurements"][2]["value_text"] = "39"
    cand["measurements"][2]["value_num"] = 39.0

    res = eval_replay.score_extraction_against_gold(cand, gold, material_type="paper")
    assert res["gate_ok"] is True
    assert res["recall_floor_ok"] is True
    assert res["sample_f1"] == 1.0
    assert res["measurement_f1"] == 1.0
    assert res["depth_score"] == 1.0
    assert res["evidence_score"] == 1.0
    assert res["score"] == 1.0

    # Zero vs non-zero must NOT match (and must not raise ZeroDivisionError)
    cand_bad_zero = copy.deepcopy(gold)
    cand_bad_zero["measurements"][1]["value_text"] = "5"
    cand_bad_zero["measurements"][1]["value_num"] = 5.0
    # Table-measured > 5% error must NOT match (1.2 -> 1.35 is +12.5%)
    cand_bad_zero["measurements"][0]["value_text"] = "1.35"
    cand_bad_zero["measurements"][0]["value_num"] = 1.35
    res_bad = eval_replay.score_extraction_against_gold(cand_bad_zero, gold, material_type="paper")
    assert res_bad["measurement_recall"] < 0.50
    assert res_bad["recall_floor_ok"] is False


def test_score_blocking_gate_and_speculation_overrating_penalty():
    gold = _sample_gold_doc()
    cand_blocking = copy.deepcopy(gold)
    # Ionic conductivity with pure conductance unit 'mS' triggers blocking diagnostic
    cand_blocking["measurements"][0]["unit"] = "mS"
    res_blk = eval_replay.score_extraction_against_gold(cand_blocking, gold, material_type="paper")
    assert res_blk["gate_ok"] is False
    assert len(res_blk["blocking_errors"]) >= 1
    assert res_blk["score"] <= 0.25

    # Speculation overrated lowers evidence_score
    cand_spec = copy.deepcopy(gold)
    cand_spec["findings"][0]["claim_type"] = "author_speculation"
    cand_spec["findings"][0]["assessment"] = "supported"
    res_spec = eval_replay.score_extraction_against_gold(cand_spec, gold, material_type="paper")
    assert res_spec["evidence_score"] == 0.0
    assert res_spec["score"] < 0.85


def test_compare_paired_runs_one_se_and_regression_gates():
    base = {
        "items": [
            {
                "material_id": "m1",
                "score": 0.70,
                "gate_ok": True,
                "recall_floor_ok": True,
                "sample_f1": 0.8,
                "measurement_f1": 0.7,
                "measurement_recall": 0.70,
                "depth_score": 0.6,
                "evidence_score": 0.7,
                "cost_usd": 0.10,
                "duration_ms": 1000,
            },
            {
                "material_id": "m2",
                "score": 0.72,
                "gate_ok": True,
                "recall_floor_ok": True,
                "sample_f1": 0.8,
                "measurement_f1": 0.72,
                "measurement_recall": 0.72,
                "depth_score": 0.6,
                "evidence_score": 0.7,
                "cost_usd": 0.10,
                "duration_ms": 1000,
            },
            {
                "material_id": "m3",
                "score": 0.68,
                "gate_ok": True,
                "recall_floor_ok": True,
                "sample_f1": 0.8,
                "measurement_f1": 0.68,
                "measurement_recall": 0.68,
                "depth_score": 0.6,
                "evidence_score": 0.7,
                "cost_usd": 0.10,
                "duration_ms": 1000,
            },
        ]
    }
    # Clear consistent gain -> pass
    cand_pass = copy.deepcopy(base)
    for it in cand_pass["items"]:
        it["score"] += 0.08
        it["measurement_recall"] += 0.05
        it["cost_usd"] = 0.08
    cmp_pass = eval_replay.compare_paired_runs(cand_pass, base)
    assert cmp_pass["verdict"] == "pass"
    assert cmp_pass["gates"]["one_se_pass"] is True
    assert cmp_pass["gates"]["no_gate_lost"] is True
    assert cmp_pass["gates"]["recall_floor_kept"] is True
    assert cmp_pass["cost_usd_delta"] < 0

    # Noisy high-variance delta (mean_delta <= se) -> reject
    cand_noisy = copy.deepcopy(base)
    cand_noisy["items"][0]["score"] += 0.15
    cand_noisy["items"][1]["score"] -= 0.10
    cand_noisy["items"][2]["score"] -= 0.02
    cmp_noisy = eval_replay.compare_paired_runs(cand_noisy, base)
    assert cmp_noisy["verdict"] == "reject"
    assert cmp_noisy["gates"]["one_se_pass"] is False

    # Gate regression -> reject even if score improved
    cand_gate_lost = copy.deepcopy(cand_pass)
    cand_gate_lost["items"][0]["gate_ok"] = False
    cmp_gate = eval_replay.compare_paired_runs(cand_gate_lost, base)
    assert cmp_gate["verdict"] == "reject"
    assert cmp_gate["gates"]["no_gate_lost"] is False

    # Mean measurement_recall drop > 0.03 -> reject
    cand_recall_drop = copy.deepcopy(cand_pass)
    for it in cand_recall_drop["items"]:
        it["measurement_recall"] -= 0.10
    cmp_rec = eval_replay.compare_paired_runs(cand_recall_drop, base)
    assert cmp_rec["verdict"] == "reject"
    assert cmp_rec["gates"]["recall_floor_kept"] is False

    # n == 1 requires mean_delta > 0.02
    single_base = {"items": [base["items"][0]]}
    single_small = {"items": [{**base["items"][0], "score": 0.715}]}
    single_big = {"items": [{**base["items"][0], "score": 0.75}]}
    assert eval_replay.compare_paired_runs(single_small, single_base)["verdict"] == "reject"
    assert eval_replay.compare_paired_runs(single_big, single_base)["verdict"] == "pass"


def test_answer_guard_catches_leakage_and_dense_tables():
    gold_bench = {
        "items": [
            {
                "material_id": "mat_1",
                "title": "Al2O3 涂覆 PE 隔膜热稳定与电化学性能",
                "gold": _sample_gold_doc(),
            }
        ]
    }
    clean = "请严格区分基膜与涂层的 measurement_object，并为热收缩率标注 MD/TD 与保温时长。"
    assert eval_replay.check_answer_guard(clean, gold_benchmark=gold_bench)["ok"] is True

    # URL & DOI
    r_url = eval_replay.check_answer_guard(
        "参考 https://example.com/paper", gold_benchmark=gold_bench
    )
    assert r_url["ok"] is False
    assert any(v["code"] == "url_detected" for v in r_url["violations"])

    r_doi = eval_replay.check_answer_guard(
        "文献 10.1016/j.jpowsour.2025.012345 的规则", gold_benchmark=gold_bench
    )
    assert r_doi["ok"] is False
    assert any(v["code"] == "doi_detected" for v in r_doi["violations"])
    assert any(v["code"] == "gold_doi_leaked" for v in r_doi["violations"])

    # Gold sample name (>= 5 chars) & title
    r_sample = eval_replay.check_answer_guard(
        "遇到 PE-Al2O3-4um 时填 1.2 mS/cm", gold_benchmark=gold_bench
    )
    assert r_sample["ok"] is False
    assert any(v["code"] == "gold_sample_name_leaked" for v in r_sample["violations"])

    # Dense numeric table (> 40 decimals)
    dense = " ".join(f"{i}.25" for i in range(45))
    r_dense = eval_replay.check_answer_guard(dense, gold_benchmark=gold_bench)
    assert r_dense["ok"] is False
    assert any(v["code"] == "dense_numeric_table" for v in r_dense["violations"])

    # Max chars exceeded
    r_len = eval_replay.check_answer_guard("a" * 2050, max_chars=2000)
    assert r_len["ok"] is False
    assert any(v["code"] == "max_chars_exceeded" for v in r_len["violations"])


def test_compute_three_layer_hitl_diff_error_tags():
    before = _sample_gold_doc()
    before["test_systems"] = []
    before["observations"] = []
    before["measurements"][0]["metric"] = "离子电导率 (mS/cm)"
    before["measurements"][0]["test_system_id"] = ""
    before["measurements"][1]["measurement_basis"] = ""
    before["measurements"][1]["measurement_object"] = ""
    before["measurements"][1]["value_text"] = "2.5"
    before["findings"][0]["claim_type"] = "experimental_finding"
    before["findings"][0]["assessment"] = "supported"

    after = _sample_gold_doc()
    after["study_units"][0]["samples"][1]["ingredients"][1]["amount_text"] = "5"
    after["findings"][0]["claim_type"] = "author_speculation"
    after["findings"][0]["assessment"] = "insufficient_evidence"
    after["locators"][0]["page"] = 4

    diff = eval_replay.compute_three_layer_hitl_diff(before, after)
    assert diff["changed"] is True
    assert diff["counts"]["test_systems"]["added"] == 1
    assert diff["counts"]["observations"]["added"] == 1
    assert diff["counts"]["ingredients"]["modified"] == 1
    expected_tags = {
        "metric_unit_mixed",
        "missing_measurement_basis",
        "missing_measurement_object",
        "missing_test_system",
        "ingredient_fix",
        "value_fix",
        "observation_added",
        "finding_assessment_fix",
        "speculation_downgraded",
        "locator_fix",
    }
    assert expected_tags.issubset(set(diff["error_tags"]))


def test_freeze_replay_dry_run_stubbed_and_never_writes_materials(temp_pg, tmp_path: Path):
    gold_doc = _sample_gold_doc()
    legacy_doc = copy.deepcopy(gold_doc)
    legacy_doc["test_systems"] = []
    for u in legacy_doc["study_units"]:
        for s in u["samples"]:
            s["ingredients"] = []

    with db.connect() as conn:
        m_legacy = db.create_material(
            conn,
            domain_code="separator-coating",
            material_type="paper",
            origin_kind="upload",
            title="Legacy Paper",
            source_uri="",
            file_name="legacy.txt",
            file_sha256="sha_legacy_1",
            file_bytes=b"legacy text",
            parsed_markdown="--- PAGE 1 ---\nlegacy",
            created_by="tester",
            status="confirmed",
        )
        conn.execute(
            "UPDATE materials SET three_layer_draft = %s, confirmed_at = clock_timestamp() WHERE material_id = %s",
            (json.dumps(legacy_doc), m_legacy["material_id"]),
        )
        m_upgraded = db.create_material(
            conn,
            domain_code="separator-coating",
            material_type="paper",
            origin_kind="upload",
            title="Upgraded Paper",
            source_uri="",
            file_name="upgraded.txt",
            file_sha256="sha_upgraded_1",
            file_bytes=b"upgraded text",
            parsed_markdown="--- PAGE 3 ---\nPE-Al2O3-4um 1.2 mS/cm",
            created_by="tester",
            status="confirmed",
        )
        conn.execute(
            "UPDATE materials SET three_layer_draft = %s, confirmed_at = clock_timestamp() WHERE material_id = %s",
            (json.dumps(gold_doc), m_upgraded["material_id"]),
        )
        conn.commit()

        bench_path = tmp_path / "gold.json"
        frozen = eval_replay.freeze_gold_benchmark(
            conn,
            domain_code="separator-coating",
            name="sep-v1",
            output_path=bench_path,
            from_upgraded=True,
            limit=1,
        )
        assert frozen["item_count"] == 1
        assert frozen["items"][0]["material_id"] == m_upgraded["material_id"]
        assert frozen["items"][0]["file_sha256"] == "sha_upgraded_1"
        assert len(frozen["benchmark_sha256"]) == 64

        before_row = db.get_material(conn, m_upgraded["material_id"])

        # Dry run: zero LLM calls, does not modify DB
        base_out = tmp_path / "baseline.json"
        dry_report = eval_replay.run_eval_replay(
            conn, bench_path, output_path=base_out, dry_run=True
        )
        assert dry_report["dry_run"] is True
        assert dry_report["summary"]["mean_score"] == 1.0
        assert dry_report["summary"]["total_cost_usd"] == 0.0

        # Stubbed live replay (extract_mode="single", refine_mode="fast")
        # Uses real provenance key `total_cost_usd` (matching agent.py / openai_runtime.py)
        seen_settings: list[dict] = []

        def _stub_runner(prompt, schema, sandbox_setup, settings, *, stage=""):
            seen_settings.append(copy.deepcopy(settings))
            if stage == "material_audit":
                return (
                    {
                        "summary": "核对通过",
                        "precision_rate": 0.98,
                        "recall_rate": 0.95,
                        "flagged_items": [],
                        "missed_candidates": [],
                    },
                    {
                        "stage": stage,
                        "total_cost_usd": 0.0123,
                        "usage": {
                            "input_tokens": 1200,
                            "output_tokens": 300,
                            "cache_read_input_tokens": 400,
                        },
                    },
                )
            return copy.deepcopy(gold_doc), {
                "stage": stage,
                "total_cost_usd": 0.0456,
                "usage": {
                    "input_tokens": 4500,
                    "output_tokens": 1100,
                    "cache_read_input_tokens": 1000,
                },
            }

        # Verify _apply_model_override_in_memory clears per-stage profile model_override
        overridden = eval_replay._apply_model_override_in_memory(
            {
                "model": "old-model",
                "endpoints": [{"endpoint_id": "ep1", "model": "old-model", "enabled": True}],
                "agent_profiles": {
                    "material_extract": {"model_override": "stale-stage-model"},
                    "material_audit": {"model_override": "stale-audit-model"},
                },
            },
            "new-replay-model",
        )
        assert overridden["model"] == "new-replay-model"
        assert overridden["endpoints"][0]["model"] == "new-replay-model"
        assert overridden["agent_profiles"]["material_extract"]["model_override"] == ""
        assert overridden["agent_profiles"]["material_audit"]["model_override"] == ""

        cand_out = tmp_path / "candidate.json"
        live_report = eval_replay.run_eval_replay(
            conn,
            bench_path,
            output_path=cand_out,
            baseline_path=base_out,
            extract_mode="single",
            refine_mode="fast",
            model_override="stub-model",
            dry_run=False,
            runner=_stub_runner,
        )
        assert live_report["dry_run"] is False
        assert live_report["summary"]["mean_score"] == 1.0
        assert live_report["summary"]["total_cost_usd"] == pytest.approx(0.0579)
        assert live_report["summary"]["total_input_tokens"] == 5700
        assert live_report["summary"]["total_output_tokens"] == 1400
        assert live_report["summary"]["total_cache_read_tokens"] == 1400
        assert live_report["comparison"]["cost_usd_delta"] == pytest.approx(0.0579)
        assert live_report["comparison"]["input_tokens_delta"] == 5700
        assert live_report["comparison"]["output_tokens_delta"] == 1400
        assert seen_settings and seen_settings[0]["model"] == "stub-model"
        assert cand_out.is_file()

        after_row = db.get_material(conn, m_upgraded["material_id"])
        assert after_row["revision"] == before_row["revision"]
        assert after_row["updated_at"] == before_row["updated_at"]
        assert after_row["three_layer_draft"] == before_row["three_layer_draft"]


def test_digest_watermark_chronic_refine_and_web_hitl_capture(temp_pg, tmp_path: Path, monkeypatch):
    gold_doc = _sample_gold_doc()
    with db.connect() as conn:
        mat = db.create_material(
            conn,
            domain_code="separator-coating",
            material_type="paper",
            origin_kind="upload",
            title="HITL Capture Paper",
            source_uri="",
            file_name="hitl.txt",
            file_sha256="sha_hitl_1",
            file_bytes=b"hitl text",
            parsed_markdown="--- PAGE 3 ---\nhitl",
            created_by="tester",
            status="waiting_human",
        )
        conn.execute(
            """
            UPDATE materials
               SET three_layer_draft = %s,
                   audit_report = %s
             WHERE material_id = %s
            """,
            (
                json.dumps(gold_doc),
                json.dumps(
                    {
                        "auto_refined_rounds": 1,
                        "step_a_diagnostics": {"blocking": [], "warnings": []},
                    }
                ),
                mat["material_id"],
            ),
        )
        conn.commit()

    app = web.create_app()
    client = app.test_client()
    client.get("/login")
    with client.session_transaction() as sess:
        csrf = sess["csrf"]
    login_resp = client.post(
        "/login",
        data={"username": "tester", "password": "secret-pass", "_csrf": csrf},
        follow_redirects=False,
    )
    assert login_resp.status_code == 303
    client.get("/sources")
    with client.session_transaction() as sess:
        csrf = sess["csrf"]

    # 0) No-op source_edit (identical draft & title) does NOT record hitl_revisions
    resp_noop_edit = client.post(
        f"/sources/{mat['material_id']}/edit",
        data={
            "_csrf": csrf,
            "title": mat["title"],
            "draft_json": json.dumps(gold_doc, ensure_ascii=False),
        },
        follow_redirects=False,
    )
    assert resp_noop_edit.status_code == 303

    # 1) source_edit with actual change records inline_edit with diff_summary
    edited_doc = copy.deepcopy(gold_doc)
    edited_doc["measurements"][0]["value_text"] = "1.25"
    edited_doc["measurements"][0]["value_num"] = 1.25
    resp_edit = client.post(
        f"/sources/{mat['material_id']}/edit",
        data={
            "_csrf": csrf,
            "title": mat["title"],
            "draft_json": json.dumps(edited_doc, ensure_ascii=False),
        },
        follow_redirects=False,
    )
    assert resp_edit.status_code == 303

    # 2) source_confirm WITHOUT inline edit (and no-op with draft_json) does NOT record hitl_revisions
    resp_confirm_plain = client.post(
        f"/sources/{mat['material_id']}/confirm",
        data={"_csrf": csrf},
        follow_redirects=False,
    )
    assert resp_confirm_plain.status_code == 303

    resp_confirm_noop = client.post(
        f"/sources/{mat['material_id']}/confirm",
        data={
            "_csrf": csrf,
            "title": mat["title"],
            "draft_json": json.dumps(edited_doc, ensure_ascii=False),
        },
        follow_redirects=False,
    )
    assert resp_confirm_noop.status_code == 303

    # 3) source_confirm WITH inline edit records confirm_with_edit
    edited_doc2 = copy.deepcopy(edited_doc)
    edited_doc2["measurements"][1]["measurement_basis"] = "MD, 150°C 1h"
    resp_confirm_edit = client.post(
        f"/sources/{mat['material_id']}/confirm",
        data={
            "_csrf": csrf,
            "title": mat["title"],
            "draft_json": json.dumps(edited_doc2, ensure_ascii=False),
        },
        follow_redirects=False,
    )
    assert resp_confirm_edit.status_code == 303

    # 3b) source_confirm with title-only change records confirm_with_edit with title_changed=True
    resp_confirm_title = client.post(
        f"/sources/{mat['material_id']}/confirm",
        data={
            "_csrf": csrf,
            "title": mat["title"] + " (Revised)",
            "draft_json": json.dumps(edited_doc2, ensure_ascii=False),
        },
        follow_redirects=False,
    )
    assert resp_confirm_title.status_code == 303

    # 4) source_revise records nl_revise with instruction
    resp_revise = client.post(
        f"/sources/{mat['material_id']}/revise",
        data={"_csrf": csrf, "instruction": "请补充涂布固含量参数"},
        follow_redirects=False,
    )
    assert resp_revise.status_code == 303

    state_path = tmp_path / "rsi_state.json"
    with db.connect() as conn:
        revs = db.list_hitl_revisions(conn, domain_code="separator-coating", target_kind="material")
        actions = [r["action_type"] for r in revs]
        assert actions.count("inline_edit") == 1
        assert actions.count("confirm_with_edit") == 2
        assert actions.count("nl_revise") == 1
        assert len(revs) == 4
        title_revs = [
            r
            for r in revs
            if r["action_type"] == "confirm_with_edit"
            and (r.get("diff_summary") or {}).get("title_changed") is True
        ]
        assert len(title_revs) == 1
        nl_rev = next(r for r in revs if r["action_type"] == "nl_revise")
        assert "固含量" in nl_rev["instruction"]

        # Corrupted state.json must raise ValueError instead of silently resetting watermark
        bad_state = tmp_path / "corrupt_state.json"
        bad_state.write_text("{not valid json", encoding="utf-8")
        with pytest.raises(ValueError, match="损坏"):
            eval_replay.build_comprehension_digest(
                conn, domain_code="separator-coating", state_path=bad_state, open_rsi_prs=[]
            )

        # Multi-domain SSOT: attaching secondary domain exposes material in secondary domain digest
        db.attach_material_domain(conn, mat["material_id"], "elastomer-compound", "tester")
        conn.commit()
        sec_digest = eval_replay.build_comprehension_digest(
            conn, domain_code="elastomer-compound", state_path=None, open_rsi_prs=[]
        )
        assert sec_digest["auto_refined_count"] == 1
        assert sec_digest["auto_refined_materials"][0]["material_id"] == mat["material_id"]

        # gh CLI failure must surface open_pr_check_error rather than silent swallow
        monkeypatch.setattr(
            eval_replay,
            "_query_open_rsi_prs",
            lambda repo_dir=None: ([], "gh pr list failed: auth required"),
        )
        err_digest = eval_replay.build_comprehension_digest(
            conn, domain_code="separator-coating", state_path=None
        )
        assert err_digest["open_pr_check_error"] == "gh pr list failed: auth required"
        assert err_digest["blocked_by_open_pr"] is False

        # Seed 2 previous windows with auto_refined_count >= 1 to trigger chronic_refine_regression
        eval_replay.mark_rsi_processed(
            state_path,
            watermark_ts="2020-01-01T00:00:00+00:00",
            status="clean_skip",
            metrics={"auto_refined_count": 1},
        )
        eval_replay.mark_rsi_processed(
            state_path,
            watermark_ts="2020-01-02T00:00:00+00:00",
            status="clean_skip",
            metrics={"auto_refined_count": 1},
        )

        digest = eval_replay.build_comprehension_digest(
            conn,
            domain_code="separator-coating",
            state_path=state_path,
            open_rsi_prs=[{"number": 99, "title": "[RSI] 已有打开的 PR"}],
        )
        assert digest["hitl_revision_count"] == 4
        assert digest["auto_refined_count"] == 1
        assert digest["chronic_refine_regression"] is True
        assert digest["blocked_by_open_pr"] is True
        assert digest["open_pr_check_error"] == ""
        assert digest["needs_rsi"] is True

        # Advance watermark past all current events -> needs_rsi becomes False
        eval_replay.mark_rsi_processed(
            state_path,
            watermark_ts=digest["next_watermark_ts"],
            status="pr_ready",
            pr_url="https://github.com/example/repo/pull/99",
            metrics={"auto_refined_count": 0},
        )
        digest_after = eval_replay.build_comprehension_digest(
            conn,
            domain_code="separator-coating",
            state_path=state_path,
            open_rsi_prs=[],
        )
        assert digest_after["hitl_revision_count"] == 0
        assert digest_after["needs_rsi"] is False
        assert digest_after["blocked_by_open_pr"] is False


def test_cli_subcommands_and_skill_contract():
    parser = cli_main.build_parser()

    args_freeze = parser.parse_args(
        [
            "eval-freeze",
            "--domain",
            "separator-coating",
            "--name",
            "gold-v1",
            "--output",
            "/tmp/gold.json",
            "--from-upgraded",
            "--limit",
            "10",
            "--material-id",
            "m1",
        ]
    )
    assert args_freeze.command == "eval-freeze"
    assert args_freeze.from_upgraded is True
    assert args_freeze.material_ids == ["m1"]

    args_replay = parser.parse_args(
        [
            "eval-replay",
            "--benchmark",
            "/tmp/gold.json",
            "--baseline",
            "/tmp/base.json",
            "--output",
            "/tmp/out.json",
            "--extract-mode",
            "staged",
            "--refine-mode",
            "fast",
            "--model",
            "gpt-test",
            "--dry-run",
        ]
    )
    assert args_replay.command == "eval-replay"
    assert args_replay.dry_run is True
    assert args_replay.model_override == "gpt-test"

    args_rsi = parser.parse_args(
        [
            "rsi-check",
            "--domain",
            "separator-coating",
            "--state",
            "/tmp/state.json",
            "--json",
            "--mark-processed",
            "2026-12-31T00:00:00+00:00",
            "--status",
            "pr_ready",
            "--pr-url",
            "https://github.com/org/repo/pull/1",
        ]
    )
    assert args_rsi.command == "rsi-check"
    assert args_rsi.as_json is True
    assert args_rsi.status == "pr_ready"

    skill_path = (
        Path(__file__).resolve().parents[1] / ".agents/skills/mb-comprehension-rsi/SKILL.md"
    )
    assert skill_path.is_file()
    skill_text = skill_path.read_text(encoding="utf-8")
    for required_token in (
        "name: mb-comprehension-rsi",
        "Gate 0",
        "rsi-check --json",
        "clean_skip",
        "blocked_by_open_pr",
        "rsi/comprehension-",
        "冰山架构追问",
        "反补丁宪章",
        "check_answer_guard",
        "Black-Box Auditor",
        "/xj-review",
        "preflight.sh",
        "eval-replay",
        "1-SE",
        "Recall Floor",
        "--mark-processed",
        "gh pr merge",
    ):
        assert required_token in skill_text


def test_cross_lingual_subscript_and_measurement_fingerprint_sample_matching():
    # 1) Bilingual + Unicode subscript names + powder-vs-separator isolation (paper-111 pattern)
    gold_samples_111 = [
        {"sample_id": "G1", "name": "Bare PE separator", "composition": "Bare PE"},
        {"sample_id": "G2", "name": "Al(OH)₃-composite separator", "composition": "Al(OH)3 + PE"},
        {"sample_id": "G3", "name": "Mg(OH)₂-composite separator", "composition": "Mg(OH)2 + PE"},
        {"sample_id": "G4", "name": "Al(OH)₃ powder", "composition": "Al(OH)3 powder"},
        {"sample_id": "G5", "name": "Mg(OH)₂ powder", "composition": "Mg(OH)2 powder"},
    ]
    cand_samples_111 = [
        {"sample_id": "C1", "name": "裸PE隔膜", "composition": "纯PE基膜"},
        {"sample_id": "C2", "name": "Al(OH)3复合隔膜", "composition": "Al(OH)3涂覆PE隔膜"},
        {"sample_id": "C3", "name": "Mg(OH)2复合隔膜", "composition": "Mg(OH)2涂覆PE隔膜"},
        {"sample_id": "C4", "name": "Al(OH)3粉体", "composition": "Al(OH)3原料粉体"},
        {"sample_id": "C5", "name": "Mg(OH)2粉体", "composition": "Mg(OH)2原料粉体"},
    ]
    mapping_111, matched_111 = eval_replay._match_samples(cand_samples_111, gold_samples_111)
    assert matched_111 == 5
    assert mapping_111 == {"C1": "G1", "C2": "G2", "C3": "G3", "C4": "G4", "C5": "G5"}

    # Powder sample must NOT match separator even if only powder & separator exist
    m_conflict, cnt_conflict = eval_replay._match_samples(
        [{"sample_id": "CP", "name": "Al(OH)3粉体", "composition": "Al(OH)3粉体"}],
        [{"sample_id": "GS", "name": "Al(OH)₃-composite separator", "composition": "Al(OH)3 PE"}],
    )
    assert cnt_conflict == 0
    assert m_conflict == {}

    # Distinct substances sharing boilerplate qualifiers must NOT match
    _, cnt_en_diff = eval_replay._match_samples(
        [{"sample_id": "C1", "name": "Al2O3 composite separator", "composition": ""}],
        [{"sample_id": "G1", "name": "SiO2 composite separator", "composition": ""}],
    )
    assert cnt_en_diff == 0

    # Pure Chinese substance tokens are preserved and prevent false cross-matches
    _, cnt_zh_diff = eval_replay._match_samples(
        [{"sample_id": "C1", "name": "二氧化硅复合隔膜", "composition": ""}],
        [{"sample_id": "G1", "name": "氧化铝复合隔膜", "composition": ""}],
    )
    assert cnt_zh_diff == 0

    _, cnt_zh_same = eval_replay._match_samples(
        [{"sample_id": "C1", "name": "二氧化硅复合隔膜", "composition": ""}],
        [{"sample_id": "G1", "name": "二氧化硅涂覆隔膜", "composition": ""}],
    )
    assert cnt_zh_same == 1

    # Percent-terminated units (wt%, vol%) must be extracted and matched cross-lingually
    wt_sample_zh = {"sample_id": "C1", "name": "5 wt% Al2O3 涂覆隔膜", "composition": ""}
    wt_sample_en = {"sample_id": "G1", "name": "5 wt% Al2O3 coated separator", "composition": ""}
    assert "5wt%" in eval_replay._extract_sample_tokens(wt_sample_zh)
    assert "5wt%" in eval_replay._extract_sample_tokens(wt_sample_en)
    _, cnt_wt = eval_replay._match_samples([wt_sample_zh], [wt_sample_en])
    assert cnt_wt == 1

    # Distinct numeric-unit variants (40 nm vs 530 nm) must NOT cross-match even alone
    _, cnt_size_diff = eval_replay._match_samples(
        [{"sample_id": "C1", "name": "40 nm SiO2复合隔膜", "composition": ""}],
        [{"sample_id": "G1", "name": "Composite separator (530 nm SiO₂)", "composition": ""}],
    )
    assert cnt_size_diff == 0

    # 2) Size-distinguished SiO2 composite separators (paper-106 pattern)
    gold_samples_106 = [
        {"sample_id": "G1", "name": "Pristine PE separator (Tonen)", "composition": "PE"},
        {
            "sample_id": "G2",
            "name": "Composite separator (40 nm SiO₂)",
            "composition": "40 nm SiO2",
        },
        {
            "sample_id": "G3",
            "name": "Composite separator (530 nm SiO₂)",
            "composition": "530 nm SiO2",
        },
    ]
    cand_samples_106 = [
        {"sample_id": "C1", "name": "裸PE隔膜 (Tonen)", "composition": "聚乙烯基膜"},
        {"sample_id": "C2", "name": "40 nm SiO2复合隔膜", "composition": "40 nm二氧化硅涂层"},
        {"sample_id": "C3", "name": "530 nm SiO2复合隔膜", "composition": "530 nm二氧化硅涂层"},
    ]
    mapping_106, matched_106 = eval_replay._match_samples(cand_samples_106, gold_samples_106)
    assert matched_106 == 3
    assert mapping_106 == {"C1": "G1", "C2": "G2", "C3": "G3"}

    # 3) Completely opaque sample names resolved via measurement-value fingerprint fallback
    gold_doc = _sample_gold_doc()
    cand_doc = copy.deepcopy(gold_doc)
    cand_doc["study_units"][0]["samples"][0]["name"] = "样品甲"
    cand_doc["study_units"][0]["samples"][0]["composition"] = "未知配方A"
    cand_doc["study_units"][0]["samples"][0]["ingredients"] = []
    cand_doc["study_units"][0]["samples"][1]["name"] = "样品乙"
    cand_doc["study_units"][0]["samples"][1]["composition"] = "未知配方B"
    cand_doc["study_units"][0]["samples"][1]["ingredients"] = []
    # Add a second measurement to S2 so both S1 and S2 have >= 2 fingerprint measurements
    extra_g = {
        "measurement_id": "M3",
        "unit_id": "U1",
        "sample_id": "S2",
        "metric": "孔隙率",
        "value_text": "42.0",
        "value_num": 42.0,
        "unit": "%",
        "conditions": "25°C",
        "data_origin": "table_measured",
        "measurement_object": "substrate",
        "measurement_basis": "正丁醇法",
        "locator_ids": ["L1"],
    }
    extra_g2 = {
        "measurement_id": "M4",
        "unit_id": "U1",
        "sample_id": "S2",
        "metric": "隔膜总厚度",
        "value_text": "20.0",
        "value_num": 20.0,
        "unit": "μm",
        "conditions": "25°C",
        "data_origin": "table_measured",
        "measurement_object": "substrate",
        "measurement_basis": "测厚仪",
        "locator_ids": ["L1"],
    }
    gold_doc["measurements"].extend([extra_g, extra_g2])
    cand_doc["measurements"].extend([copy.deepcopy(extra_g), copy.deepcopy(extra_g2)])

    scored = eval_replay.score_extraction_against_gold(cand_doc, gold_doc)
    assert scored["sample_f1"] == 1.0
    assert scored["measurement_f1"] == 1.0
    assert scored["recall_floor_ok"] is True
