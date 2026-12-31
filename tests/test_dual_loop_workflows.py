"""End-to-end behavior tests for MB (MaterialBrain) dual-loop workflows."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from material_brain import agent, db, parser, seed, web, worker
from tests.test_schemas_and_sandbox import sample_three_layer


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
    with tempfile.TemporaryDirectory(prefix="mb-pg-", dir="/tmp") as sock_root:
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
                db.upsert_model_endpoint(
                    conn,
                    endpoint_id="ep-primary",
                    name="主模型服务",
                    provider_base_url="https://api.tokenkey.dev",
                    api_key="sk-db-dummy1",
                    model="gpt-6.3-astra",
                    actor="system",
                )
                db.upsert_account(conn, "researcher", "pw-test")
                seed.seed_demo(conn, actor="researcher")
                conn.commit()
            yield dsn
        finally:
            subprocess.run(
                [pg_ctl, "-D", str(data_dir), "stop", "-m", "immediate"],
                capture_output=True,
                check=False,
            )


def _csrf(html_text: str) -> str:
    match = re.search(r'name="_csrf"\s+value="([^"]+)"', html_text)
    assert match, "missing CSRF token"
    return match[1]


def _fake_runner(prompt: str, schema: dict, sandbox_setup, settings: dict, *, stage: str = "agent"):
    if stage == "material_extract":
        doc = sample_three_layer("新上传隔膜专利")
        if "修订" in prompt:
            doc["measurements"][0]["value_text"] = "4.2"
        return doc, {"stage": stage, "agent": "claude", "model": settings["model"]}
    if stage == "material_chart_extract":
        return {
            "measurements": [],
            "observations": [],
            "locators": [],
            "skipped_figures": [],
        }, {"stage": stage, "agent": "claude", "model": settings["model"]}
    if stage == "material_insight_synth":
        return {
            "study_unit_updates": [],
            "findings": [],
            "locators": [],
        }, {"stage": stage, "agent": "claude", "model": settings["model"]}
    if stage in ("material_audit", "rd_feedback_audit"):
        return {
            "precision_rate": 0.97,
            "recall_rate": 0.93,
            "summary": "回源核验通过。",
            "flagged_items": [],
            "missed_candidates": [],
        }, {"stage": stage, "agent": "claude", "model": settings["model"]}
    if stage == "rd_plan":
        return {
            "generated_title": "160°C 交联聚酰亚胺复合隔膜耐热验证",
            "hypothesis": "加入 5% 交联剂可提升耐温性。",
            "evidence_citations": [
                {"material_id": "demo-elastomer-exp", "item_id": "m1", "relevance": "参考对照"}
            ],
            "experimental_matrix": [
                {
                    "sample_name": "Exp-5",
                    "role": "实验组",
                    "formulation_or_process": "Al2O3 + 5% PI",
                    "expected_effect": "收缩 <= 4%",
                }
            ],
            "test_protocol": "160°C 烘箱 30 min",
            "success_criteria": [
                {"metric": "热收缩率", "target": "<= 4", "unit": "%", "method": "烘箱法"}
            ],
            "risk_boundaries": "避免孔隙堵塞",
        }, {"stage": stage, "agent": "claude", "model": settings["model"]}
    if stage == "rd_feedback":
        return {
            "goal_achieved": "achieved",
            "evaluation_summary": "Exp-5 实测 160°C 热收缩率 3.5%，达成目标。",
            "next_iteration_advice": "扩大批次涂布验证。",
            "new_material": sample_three_layer("Exp-5 160°C 耐热涂覆实验记录"),
        }, {"stage": stage, "agent": "claude", "model": settings["model"]}
    raise AssertionError(f"unexpected stage: {stage}")


def test_mb_dual_loops_auto_title_and_dual_library_views(temp_pg):
    app = web.create_app()
    client = app.test_client()

    # Login
    login_html = client.get("/login").get_data(as_text=True)
    assert "MaterialBrain" in login_html
    res = client.post(
        "/login",
        data={"_csrf": _csrf(login_html), "username": "researcher", "password": "pw-test"},
        follow_redirects=True,
    )
    assert res.status_code == 200

    # Settings encrypts API key and displays only 4-char prefix/suffix masked preview + HTTP proxy
    s_html = client.get("/settings").get_data(as_text=True)
    res = client.post(
        "/settings",
        data={
            "_csrf": _csrf(s_html),
            "version": "1",
            "provider_base_url": "https://api.tokenkey.dev",
            "api_key": "sk-secret-mb-9988",
            "model": "gpt-6.3-astra",
            "proxy_url": "http://127.0.0.1:7890",
            "timeout_seconds": "300",
            "max_budget_usd": "1.5",
        },
        follow_redirects=True,
    )
    runtime_html = res.get_data(as_text=True)
    assert "sk-secret-mb-9988" not in runtime_html
    assert "sk-s****9988" in runtime_html
    assert "http://127.0.0.1:7890" in runtime_html

    # Reject socks5 proxy URL in settings
    bad_proxy_res = client.post(
        "/settings",
        data={
            "_csrf": _csrf(runtime_html),
            "version": "2",
            "provider_base_url": "https://api.tokenkey.dev",
            "api_key": "",
            "model": "gpt-6.3-astra",
            "proxy_url": "socks5://127.0.0.1:1171",
            "timeout_seconds": "300",
            "max_budget_usd": "1.5",
        },
    )
    assert bad_proxy_res.status_code == 400

    # 1. Material upload -> Agent extract & audit -> HITL revise & edit -> confirm -> Science Library dual views
    src_html = client.get("/sources").get_data(as_text=True)
    assert 'id="btn-toggle-new-source"' in src_html
    assert 'id="new-source-drawer" class="panel" hidden' in src_html
    assert "create_domain" not in src_html

    # Domain management in /settings -> visible across /settings, /sources, /library, /tasks
    set_html = client.get("/settings").get_data(as_text=True)
    res_dom = client.post(
        "/settings/domains",
        data={
            "_csrf": _csrf(set_html),
            "mode": "create",
            "domain_code": "solid-electrolyte",
            "name": "固态电解质",
            "description": "硫化物与氧化物固态电解质",
            "focus_hints": "离子电导率、界面阻抗",
        },
        follow_redirects=True,
    )
    assert res_dom.status_code == 200
    assert "固态电解质" in res_dom.get_data(as_text=True)
    for route in ("/sources", "/library", "/tasks"):
        assert "固态电解质" in client.get(route).get_data(as_text=True)

    res = client.post(
        "/sources",
        data={
            "_csrf": _csrf(src_html),
            "domain_code": "separator-coating",
            "material_type": "patent",
            "raw_text": "实施例1：PE-Al2O3 在 140°C 热收缩率为 4.2%。",
        },
        follow_redirects=False,
    )
    mat_path = res.headers["Location"]
    assert worker.process_next_run(runner=_fake_runner)

    detail_html = client.get(mat_path).get_data(as_text=True)
    assert "97%" in detail_html
    assert "新上传隔膜专利" not in client.get("/library").get_data(as_text=True)

    client.post(
        f"{mat_path}/revise", data={"_csrf": _csrf(detail_html), "instruction": "修订数值为 4.2"}
    )
    assert worker.process_next_run(runner=_fake_runner)
    detail_html = client.get(mat_path).get_data(as_text=True)
    assert "4.2" in detail_html

    edited = sample_three_layer("耐高温涂覆隔膜（MB 定稿）")
    client.post(
        f"{mat_path}/edit",
        data={
            "_csrf": _csrf(detail_html),
            "title": "耐高温涂覆隔膜（MB 定稿）",
            "draft_json": json.dumps(edited, ensure_ascii=False),
        },
    )
    detail_html = client.get(mat_path).get_data(as_text=True)
    client.post(f"{mat_path}/confirm", data={"_csrf": _csrf(detail_html)})

    # Science Library: dual views (measurements & findings), NO record_type dropdown
    lib_meas = client.get("/library?view=measurements").get_data(as_text=True)
    assert "定量实测" in lib_meas and "科学结论" in lib_meas
    assert 'name="record_type"' not in lib_meas
    assert "耐高温涂覆隔膜（MB 定稿）" in lib_meas
    assert "热收缩率" in lib_meas

    lib_find = client.get("/library?view=findings").get_data(as_text=True)
    assert "Al2O3 涂层显著抑制 PE 隔膜高温热收缩。" in lib_find

    # 2. R&D Space: NO title input on create -> unique MB-RD-XXXX ID -> Agent generates title -> human edits title
    tasks_html = client.get("/tasks").get_data(as_text=True)
    assert 'name="title"' not in tasks_html
    res = client.post(
        "/tasks",
        data={
            "_csrf": _csrf(tasks_html),
            "domain_code": "separator-coating",
            "goal_input": "目标：将 160°C 热收缩率降至 4% 以下且保持电导率",
        },
        follow_redirects=False,
    )
    task_path = res.headers["Location"]
    assert task_path.startswith("/tasks/MB-RD-")
    assert worker.process_next_run(runner=_fake_runner)

    task_html = client.get(task_path).get_data(as_text=True)
    assert "160°C 交联聚酰亚胺复合隔膜耐热验证" in task_html

    # Human edits title -> preserved across subsequent Agent revisions
    client.post(
        f"{task_path}/title",
        data={"_csrf": _csrf(task_html), "title": "人工定制：160°C PI 复合隔膜验证"},
    )
    task_html = client.get(task_path).get_data(as_text=True)
    assert "人工定制：160°C PI 复合隔膜验证" in task_html
    client.post(
        f"{task_path}/revise", data={"_csrf": _csrf(task_html), "instruction": "增加对照组"}
    )
    assert worker.process_next_run(runner=_fake_runner)
    task_html = client.get(task_path).get_data(as_text=True)
    assert "人工定制：160°C PI 复合隔膜验证" in task_html

    # Lock -> feedback -> auto-produces new experiment_record material -> confirm -> visible in Science Library
    client.post(f"{task_path}/lock", data={"_csrf": _csrf(task_html)})
    locked_html = client.get(task_path).get_data(as_text=True)
    client.post(
        f"{task_path}/feedback", data={"_csrf": _csrf(locked_html), "notes": "Exp-5 实测 3.5%"}
    )
    assert worker.process_next_run(runner=_fake_runner)

    done_html = client.get(task_path).get_data(as_text=True)
    mat_link = re.search(r'href="(/sources/mat-[^"]+)"', done_html)
    assert mat_link
    prod_html = client.get(mat_link[1]).get_data(as_text=True)
    client.post(f"{mat_link[1]}/confirm", data={"_csrf": _csrf(prod_html)})
    assert "Exp-5 160°C 耐热涂覆实验记录" in client.get("/library?view=measurements").get_data(
        as_text=True
    )

    # 3. Hot-reload Agent profile in /settings -> next worker run uses updated prompt & model immediately
    assert list(agent.DEFAULT_AGENT_PROFILES.keys()) == [
        "material_extract",
        "material_chart_extract",
        "material_insight_synth",
        "rd_plan",
        "rd_feedback",
        "material_audit",
        "rd_feedback_audit",
        "material_closure_repair",
    ]
    ag_html = client.get("/settings?tab=agents&agent=material_extract").get_data(as_text=True)
    assert "素材解析专家" in ag_html
    assert "Agent 专家" in ag_html
    assert "Agent 指令配置" not in ag_html
    assert "材料领域配置" not in ag_html
    assert "模型与接口设置" not in ag_html
    assert "--bare" not in runtime_html
    assert ag_html.index("材料领域") < ag_html.index("模型服务")
    assert ag_html.index('name="prompt_template"') < ag_html.index('name="system_prompt"')
    assert ag_html.index('name="system_prompt"') < ag_html.index('name="allowed_tools"')
    assert ag_html.index('name="system_prompt"') < ag_html.index('name="model_override"')
    res_ag = client.post(
        "/settings/agents/material_extract",
        data={
            "_csrf": _csrf(ag_html),
            "allowed_tools": ["Read"],
            "effort": "high",
            "model_override": "gpt-6.3-astra-hot",
            "timeout_override": "180",
            "max_budget_override": "1.0",
            "system_prompt": "仅依据实测数据",
            "prompt_template": "HOT_RELOADED_PROMPT 领域：{domain_name} 类型：{material_type}",
        },
        follow_redirects=True,
    )
    assert "已保存" in res_ag.get_data(as_text=True)

    seen_calls: list[tuple[str, str, list[str]]] = []

    def _recording_runner(
        prompt: str, schema: dict, sandbox_setup, settings: dict, *, stage: str = "agent"
    ):
        prof = settings["agent_profiles"][stage]
        seen_calls.append((stage, prompt, prof["allowed_tools"], prof["model_override"]))
        return _fake_runner(prompt, schema, sandbox_setup, settings, stage=stage)

    src_html = client.get("/sources").get_data(as_text=True)
    client.post(
        "/sources",
        data={
            "_csrf": _csrf(src_html),
            "domain_code": "separator-coating",
            "material_type": "paper",
            "raw_text": "热收缩率 3.1%",
        },
    )
    assert worker.process_next_run(runner=_recording_runner)
    extract_call = next(c for c in seen_calls if c[0] == "material_extract")
    assert extract_call[1].startswith("HOT_RELOADED_PROMPT 领域：电池隔膜 类型：paper")
    assert extract_call[2] == ["Read"]
    assert extract_call[3] == "gpt-6.3-astra-hot"

    # Reset back to factory default
    ag_html = client.get("/settings?tab=agents&agent=material_extract").get_data(as_text=True)
    res_reset = client.post(
        "/settings/agents/material_extract/reset",
        data={"_csrf": _csrf(ag_html)},
        follow_redirects=True,
    )
    assert "已恢复默认" in res_reset.get_data(as_text=True)


def test_recover_stale_runs_and_revision_fencing(temp_pg):
    with db.connect() as conn:
        mat = db.create_material(
            conn,
            domain_code="separator-coating",
            material_type="paper",
            origin_kind="upload",
            title="僵尸恢复测试素材",
            source_uri="",
            file_name="orphan.md",
            file_sha256="deadbeef",
            file_bytes=b"data",
            parsed_markdown="## Page 1\n\ndata",
            created_by="researcher",
            status="running",
        )
        run_id = db.enqueue_run(
            conn, "material_extract", mat["material_id"], mat["revision"], "researcher"
        )
        conn.execute(
            "UPDATE agent_runs SET state = 'running', started_at = clock_timestamp() - interval '3600 seconds' WHERE run_id = %s",
            (run_id,),
        )
        conn.commit()

        # Timeout check with 2100s recovers old run
        recovered = db.recover_stale_runs(conn, stale_seconds=2100)
        conn.commit()
        assert recovered == 1
        updated_mat = db.get_material(conn, mat["material_id"])
        assert updated_mat["status"] == "failed"
        assert "自动回收" in updated_mat["error_message"]

        # Startup check (stale_seconds=None) recovers any active running task
        conn.execute(
            "UPDATE materials SET status = 'waiting_human', three_layer_draft = %s, revision = revision + 1 WHERE material_id = %s",
            (json.dumps(sample_three_layer("并发栅栏素材")), mat["material_id"]),
        )
        mat2 = db.get_material(conn, mat["material_id"])
        stale_run_id = db.enqueue_run(
            conn, "material_extract", mat2["material_id"], mat2["revision"], "researcher"
        )
        # Simulate human advancing revision before worker commits
        conn.execute(
            "UPDATE materials SET revision = revision + 1 WHERE material_id = %s",
            (mat2["material_id"],),
        )
        conn.commit()

    assert worker.process_next_run(runner=_fake_runner)
    with db.connect() as conn:
        run_row = conn.execute(
            "SELECT state, error_code FROM agent_runs WHERE run_id = %s", (stale_run_id,)
        ).fetchone()
        assert run_row["state"] == "failed"
        assert run_row["error_code"] == "STALE_REVISION"


def test_structured_hitl_editing_positive_and_negative(temp_pg):
    app = web.create_app()
    client = app.test_client()
    login_html = client.get("/login").get_data(as_text=True)
    client.post(
        "/login", data={"_csrf": _csrf(login_html), "username": "researcher", "password": "pw-test"}
    )

    with db.connect() as conn:
        mat = db.create_material(
            conn,
            domain_code="separator-coating",
            material_type="paper",
            origin_kind="upload",
            title="可视化直编测试",
            source_uri="",
            file_name="edit.md",
            file_sha256="abcd",
            file_bytes=b"data",
            parsed_markdown="## Page 1\n\n5%",
            created_by="researcher",
            status="waiting_human",
        )
        conn.execute(
            "UPDATE materials SET three_layer_draft = %s WHERE material_id = %s",
            (json.dumps(sample_three_layer("可视化直编测试")), mat["material_id"]),
        )
        task = db.create_rd_task(
            conn,
            domain_code="separator-coating",
            goal_input="降低热收缩率至 3% 以下",
            created_by="researcher",
        )
        plan = {
            "generated_title": "耐热隔膜配方优化",
            "hypothesis": "初始假设",
            "evidence_citations": [],
            "experimental_matrix": [
                {
                    "sample_name": "S1",
                    "role": "实验组",
                    "formulation_or_process": "Al2O3 10%",
                    "expected_effect": "收缩<3%",
                }
            ],
            "test_protocol": "150°C / 30min",
            "success_criteria": [
                {"metric": "热收缩率", "target": "<3", "unit": "%", "method": "烘箱法"}
            ],
            "risk_boundaries": "湿度<30%",
        }
        conn.execute(
            "UPDATE rd_tasks SET plan_draft = %s, plan_status = 'waiting_human' WHERE task_id = %s",
            (json.dumps(plan), task["task_id"]),
        )
        conn.commit()

    detail_html = client.get(f"/sources/{mat['material_id']}").get_data(as_text=True)
    # Positive structured edit on material
    res_ok = client.post(
        f"/sources/{mat['material_id']}/edit",
        data={
            "_csrf": _csrf(detail_html),
            "edit_mode": "structured",
            "title": "可视化直编测试（已人工修订）",
            "abstract_zh": "人工修订后的核心摘要",
            "meas_0_value_text": "4.2",
            "loc_0_page": "3",
        },
        follow_redirects=True,
    )
    assert res_ok.status_code == 200
    body = res_ok.get_data(as_text=True)
    assert ">4.2</textarea>" in body
    assert 'value="3"' in body
    assert 'onclick="jumpPdf(' not in body  # non-PDF source shows no PDF jump button
    assert "jumpPdfEvidence" not in body
    assert 'name="draft_json"' not in body
    assert "直接编辑原始三层 JSON" not in body

    # Negative structured edit: invalid L3 page = 0 -> 400
    res_bad_page = client.post(
        f"/sources/{mat['material_id']}/edit",
        data={
            "_csrf": _csrf(body),
            "edit_mode": "structured",
            "title": "可视化直编测试（已人工修订）",
            "loc_0_page": "0",
        },
    )
    assert res_bad_page.status_code == 400

    # Positive & negative structured edit on R&D plan
    t_html = client.get(f"/tasks/{task['task_id']}").get_data(as_text=True)
    res_tok = client.post(
        f"/tasks/{task['task_id']}/edit",
        data={
            "_csrf": _csrf(t_html),
            "edit_mode": "structured",
            "hypothesis": "人工优化后的新假设",
            "crit_0_target": "<2.5",
        },
        follow_redirects=True,
    )
    assert res_tok.status_code == 200
    t_body = res_tok.get_data(as_text=True)
    assert "人工优化后的新假设" in t_body
    assert "&lt;2.5" in t_body or "<2.5" in t_body
    assert 'name="plan_json"' not in t_body
    assert "直接编辑原始方案 JSON" not in t_body

    res_tbad = client.post(
        f"/tasks/{task['task_id']}/edit",
        data={
            "_csrf": _csrf(t_body),
            "edit_mode": "structured",
            "hypothesis": "",
        },
    )
    assert res_tbad.status_code == 400

    # Invalid inline lock: empty hypothesis -> 400 and stays waiting_human
    res_bad_lock = client.post(
        f"/tasks/{task['task_id']}/lock",
        data={
            "_csrf": _csrf(t_body),
            "edit_mode": "structured",
            "hypothesis": "",
        },
    )
    assert res_bad_lock.status_code == 400

    # Unified atomic edit + lock in one POST -> saves new hypothesis & transitions to locked
    res_lock = client.post(
        f"/tasks/{task['task_id']}/lock",
        data={
            "_csrf": _csrf(t_body),
            "edit_mode": "structured",
            "hypothesis": "一步保存并锁定的新假设",
            "crit_0_target": "<2.2",
        },
        follow_redirects=True,
    )
    assert res_lock.status_code == 200
    locked_body = res_lock.get_data(as_text=True)
    assert "方案已锁定" in locked_body
    assert "一步保存并锁定的新假设" in locked_body
    assert "实验方案已保存并锁定" in locked_body

    for endpoint, extra in (
        ("edit", {"edit_mode": "structured", "hypothesis": "篡改锁定假设"}),
        ("revise", {"instruction": "篡改锁定方案"}),
        ("lock", {}),
        ("retry", {}),
    ):
        resp = client.post(
            f"/tasks/{task['task_id']}/{endpoint}",
            data={"_csrf": _csrf(locked_body), **extra},
        )
        assert resp.status_code == 400, f"expected 400 for locked /{endpoint}"

    # Double-submitting feedback while rd_feedback is queued must be blocked (400)
    fb1 = client.post(
        f"/tasks/{task['task_id']}/feedback",
        data={"_csrf": _csrf(locked_body), "notes": "第一条回流记录"},
    )
    assert fb1.status_code == 303
    fb2 = client.post(
        f"/tasks/{task['task_id']}/feedback",
        data={"_csrf": _csrf(locked_body), "notes": "重复连点回流记录"},
    )
    assert fb2.status_code == 400

    # Confirmed material re-edited back to waiting_human must show re-confirmation notice
    res_conf = client.post(
        f"/sources/{mat['material_id']}/confirm",
        data={"_csrf": _csrf(body)},
        follow_redirects=True,
    )
    assert "已由 <strong>researcher</strong> 确认入库" in res_conf.get_data(as_text=True)
    res_reedit = client.post(
        f"/sources/{mat['material_id']}/edit",
        data={
            "_csrf": _csrf(res_conf.get_data(as_text=True)),
            "edit_mode": "structured",
            "title": "二次修订后待重新确认",
        },
        follow_redirects=True,
    )
    reedit_html = res_reedit.get_data(as_text=True)
    assert "人工修订后待重新确认入库" in reedit_html
    assert "已由 <strong>researcher</strong> 确认入库" not in reedit_html


def test_material_soft_delete_and_restore_lifecycle(temp_pg):
    app = web.create_app()
    client = app.test_client()
    login_html = client.get("/login").get_data(as_text=True)
    client.post(
        "/login", data={"_csrf": _csrf(login_html), "username": "researcher", "password": "pw-test"}
    )

    with db.connect() as conn:
        running_mat = db.create_material(
            conn,
            domain_code="separator-coating",
            material_type="paper",
            origin_kind="upload",
            title="运行中禁止删除素材",
            source_uri="",
            file_name="run.md",
            file_sha256="111",
            file_bytes=b"run",
            parsed_markdown="## Page 1\n\nrun",
            created_by="researcher",
            status="running",
        )
        conf_mat = db.create_material(
            conn,
            domain_code="separator-coating",
            material_type="paper",
            origin_kind="upload",
            title="软删除测试已确认素材",
            source_uri="",
            file_name="conf.md",
            file_sha256="222",
            file_bytes=b"conf",
            parsed_markdown="## Page 1\n\nconf",
            created_by="researcher",
            status="waiting_human",
        )
        conn.execute(
            "UPDATE materials SET three_layer_draft = %s, status = 'confirmed', confirmed_by = 'researcher' WHERE material_id = %s",
            (json.dumps(sample_three_layer("软删除测试已确认素材")), conf_mat["material_id"]),
        )
        conn.commit()

    src_html = client.get("/sources").get_data(as_text=True)
    assert "软删除测试已确认素材" in src_html
    assert "软删除测试已确认素材" in client.get("/library?view=measurements").get_data(as_text=True)

    # Negative: running material cannot be deleted
    res_run_del = client.post(
        f"/sources/{running_mat['material_id']}/delete",
        data={"_csrf": _csrf(src_html)},
    )
    assert res_run_del.status_code == 400

    # Positive: soft delete hides from default /sources, /library, and domain knowledge pack
    res_del = client.post(
        f"/sources/{conf_mat['material_id']}/delete",
        data={"_csrf": _csrf(src_html)},
        follow_redirects=True,
    )
    assert res_del.status_code == 200
    after_del_html = res_del.get_data(as_text=True)
    assert "软删除测试已确认素材" not in after_del_html
    assert "软删除测试已确认素材" not in client.get("/library?view=measurements").get_data(
        as_text=True
    )
    with db.connect() as conn:
        domain_ids = [
            m["material_id"] for m in db.list_confirmed_domain_materials(conn, "separator-coating")
        ]
        assert conf_mat["material_id"] not in domain_ids

    # Negative: deleted material cannot be edited or retried until restored
    del_detail = client.get(f"/sources/{conf_mat['material_id']}").get_data(as_text=True)
    assert "该素材已删除" in del_detail
    assert (
        client.post(
            f"/sources/{conf_mat['material_id']}/retry", data={"_csrf": _csrf(del_detail)}
        ).status_code
        == 400
    )

    # Visible under ?status=deleted and restorable back to confirmed
    trash_html = client.get("/sources?status=deleted").get_data(as_text=True)
    assert "软删除测试已确认素材" in trash_html
    res_restore = client.post(
        f"/sources/{conf_mat['material_id']}/restore",
        data={"_csrf": _csrf(trash_html)},
        follow_redirects=True,
    )
    assert res_restore.status_code == 200
    assert "已确认入库" in res_restore.get_data(as_text=True)
    assert "软删除测试已确认素材" in client.get("/library?view=measurements").get_data(as_text=True)


def test_dynamic_worker_concurrency_and_lightweight_rd_sandbox(temp_pg):
    import tempfile
    import threading
    import time

    app = web.create_app()
    client = app.test_client()
    login_html = client.get("/login").get_data(as_text=True)
    client.post(
        "/login", data={"_csrf": _csrf(login_html), "username": "researcher", "password": "pw-test"}
    )

    # 1. Invalid worker_concurrency (0 and 9) must be rejected (400)
    rt_html = client.get("/settings?tab=runtime").get_data(as_text=True)
    assert 'name="worker_concurrency"' in rt_html
    for bad_val in ("0", "9"):
        bad_res = client.post(
            "/settings",
            data={
                "_csrf": _csrf(rt_html),
                "version": "1",
                "provider_base_url": "https://api.tokenkey.dev",
                "api_key": "",
                "model": "gpt-6.3-astra",
                "proxy_url": "",
                "worker_concurrency": bad_val,
                "timeout_seconds": "600",
                "max_budget_usd": "2.0",
            },
        )
        assert bad_res.status_code == 400

    # 2. Enqueue 3 material_extract runs -> default worker_concurrency=3 executes all 3 in parallel
    with db.connect() as conn:
        for i in range(3):
            mat = db.create_material(
                conn,
                domain_code="separator-coating",
                material_type="paper",
                origin_kind="upload",
                title=f"并发素材-{i}",
                source_uri="",
                file_name=f"c-{i}.md",
                file_sha256=f"sha-{i}",
                file_bytes=b"data",
                parsed_markdown="## Page 1\n\ndata",
                created_by="researcher",
                status="running",
            )
            db.enqueue_run(
                conn, "material_extract", mat["material_id"], mat["revision"], "researcher"
            )
        conn.commit()

    barrier = threading.Barrier(3, timeout=6)

    def _parallel_runner(
        prompt: str, schema: dict, sandbox_setup, settings: dict, *, stage: str = "agent"
    ):
        if stage == "material_extract":
            barrier.wait()
        return _fake_runner(prompt, schema, sandbox_setup, settings, stage=stage)

    w = worker.AgentWorker(db.connect, poll_interval=0.05, runner=_parallel_runner).start()
    try:
        deadline = time.time() + 8
        while time.time() < deadline:
            with db.connect() as conn:
                rem = conn.execute(
                    "SELECT count(*) AS n FROM agent_runs WHERE state IN ('queued', 'running')"
                ).fetchone()["n"]
            if rem == 0:
                break
            time.sleep(0.05)
        assert rem == 0, "3 parallel runs did not finish in time"
    finally:
        w.stop(timeout=5)

    # 3. Dynamically lower worker_concurrency to 1 via /settings -> max in-flight must be 1
    rt_html = client.get("/settings?tab=runtime").get_data(as_text=True)
    ok_res = client.post(
        "/settings",
        data={
            "_csrf": _csrf(rt_html),
            "version": "1",
            "provider_base_url": "https://api.tokenkey.dev",
            "api_key": "",
            "model": "gpt-6.3-astra",
            "proxy_url": "",
            "worker_concurrency": "1",
            "timeout_seconds": "600",
            "max_budget_usd": "2.0",
        },
        follow_redirects=True,
    )
    assert ok_res.status_code == 200
    assert "1 路并行" in ok_res.get_data(as_text=True)

    with db.connect() as conn:
        for i in range(3, 6):
            mat = db.create_material(
                conn,
                domain_code="separator-coating",
                material_type="paper",
                origin_kind="upload",
                title=f"串行素材-{i}",
                source_uri="",
                file_name=f"s-{i}.md",
                file_sha256=f"sha-s-{i}",
                file_bytes=b"data",
                parsed_markdown="## Page 1\n\ndata",
                created_by="researcher",
                status="running",
            )
            db.enqueue_run(
                conn, "material_extract", mat["material_id"], mat["revision"], "researcher"
            )
        conn.commit()

    lock = threading.Lock()
    inflight = 0
    max_inflight = 0

    def _serial_runner(
        prompt: str, schema: dict, sandbox_setup, settings: dict, *, stage: str = "agent"
    ):
        nonlocal inflight, max_inflight
        with lock:
            inflight += 1
            max_inflight = max(max_inflight, inflight)
        try:
            time.sleep(0.08)
            return _fake_runner(prompt, schema, sandbox_setup, settings, stage=stage)
        finally:
            with lock:
                inflight -= 1

    w2 = worker.AgentWorker(db.connect, poll_interval=0.05, runner=_serial_runner).start()
    try:
        deadline = time.time() + 8
        while time.time() < deadline:
            with db.connect() as conn:
                rem = conn.execute(
                    "SELECT count(*) AS n FROM agent_runs WHERE state IN ('queued', 'running')"
                ).fetchone()["n"]
            if rem == 0:
                break
            time.sleep(0.05)
        assert rem == 0
        assert max_inflight == 1
    finally:
        w2.stop(timeout=5)

    # 4. Verify L0/L1/L2 lightweight R&D sandbox (no domain_materials.json, no verbatim quotes)
    observed_files: dict[str, str] = {}

    def _inspect_rd_sandbox(
        prompt: str, schema: dict, sandbox_setup, settings: dict, *, stage: str = "agent"
    ):
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            sandbox_setup(td)
            src = td / "source"
            for p in src.rglob("*"):
                if p.is_file():
                    observed_files[str(p.relative_to(src))] = p.read_text(encoding="utf-8")
        return _fake_runner(prompt, schema, sandbox_setup, settings, stage=stage)

    with db.connect() as conn:
        confirmed = db.create_material(
            conn,
            domain_code="separator-coating",
            material_type="paper",
            origin_kind="upload",
            title="L0L1L2 检索测试文献",
            source_uri="",
            file_name="l012.md",
            file_sha256="l012",
            file_bytes=b"data",
            parsed_markdown="## Page 1\n\ndata",
            created_by="researcher",
            status="waiting_human",
        )
        draft = sample_three_layer("L0L1L2 检索测试文献")
        draft["locators"][0]["quote"] = "SUPER_VERBOSE_RAW_QUOTE_SHOULD_NOT_BE_IN_L2"
        conn.execute(
            "UPDATE materials SET three_layer_draft = %s, status = 'confirmed' WHERE material_id = %s",
            (json.dumps(draft), confirmed["material_id"]),
        )
        conn.commit()
        dom_info = db.get_domain(conn, "separator-coating")
        dom_mats = db.list_confirmed_domain_materials(conn, "separator-coating")
        settings = db.load_model_settings(conn, include_secret=True)
        task = db.create_rd_task(
            conn,
            domain_code="separator-coating",
            goal_input="降低热收缩率",
            created_by="researcher",
        )
        conn.commit()

    agent.run_rd_plan_pipeline(task, dom_info, dom_mats, settings, runner=_inspect_rd_sandbox)
    assert "domain_materials.json" not in observed_files
    assert "00_catalog.md" in observed_files
    assert "measurements.tsv" in observed_files
    assert "findings.tsv" in observed_files
    mat_card_key = f"materials/{confirmed['material_id']}.json"
    assert mat_card_key in observed_files
    assert "SUPER_VERBOSE_RAW_QUOTE_SHOULD_NOT_BE_IN_L2" not in observed_files[mat_card_key]
    assert "SUPER_VERBOSE_RAW_QUOTE_SHOULD_NOT_BE_IN_L2" not in observed_files["measurements.tsv"]


def test_multi_endpoint_failover_and_two_round_auto_refine(temp_pg, monkeypatch):
    # 1. Failover across ordered endpoints: ep-1 fails with 401 hard error -> ep-2 succeeds immediately
    monkeypatch.setattr(agent.shutil, "which", lambda _name: "/usr/bin/true")
    seen_eps: list[tuple[str, str, str]] = []

    def _fake_single(
        executable,
        prompt_builder,
        schema,
        sandbox_setup,
        *,
        model,
        endpoint,
        api_key,
        proxy_url,
        timeout,
        budget,
        tools,
        effort,
        system_prompt,
    ):
        seen_eps.append((endpoint, model, api_key))
        if endpoint == "https://bad-primary.example":
            raise agent.AgentExecutionError("AGENT_FAILED", "401 unauthorized: invalid_api_key")
        return (
            {"structured_output": {"ok": True}, "usage": {"input_tokens": 10}},
            {"ok": True},
            "prompt",
            "exec-1",
            "2026-12-19T00:00:00+00:00",
            42,
        )

    monkeypatch.setattr(agent, "_invoke_single_endpoint", _fake_single)
    out, prov = agent.invoke_claude_sandbox(
        "test",
        {"type": "object"},
        lambda wd: None,
        {
            "max_attempts": 3,
            "endpoints": [
                {
                    "endpoint_id": "ep-1",
                    "name": "主节点",
                    "provider_base_url": "https://bad-primary.example",
                    "api_key": "sk-bad",
                    "model": "m-1",
                    "enabled": True,
                },
                {
                    "endpoint_id": "ep-2",
                    "name": "备用节点",
                    "provider_base_url": "https://good-backup.example",
                    "api_key": "sk-good",
                    "model": "m-2",
                    "enabled": True,
                },
            ],
        },
        sleep_fn=lambda _s: None,
    )
    assert out == {"ok": True}
    assert prov["endpoint_id"] == "ep-2"
    assert prov["model"] == "m-2"
    assert prov["attempt_count"] == 2
    assert len(prov["attempt_trace"]) == 2
    assert seen_eps == [
        ("https://bad-primary.example", "m-1", "sk-bad"),
        ("https://good-backup.example", "m-2", "sk-good"),
    ]

    # 2. 2-round auto-refine: audit flags issues on round 0 and round 1, passes on round 2
    with db.connect() as conn:
        dom = db.get_domain(conn, "separator-coating")
        mat = db.create_material(
            conn,
            domain_code="separator-coating",
            material_type="paper",
            origin_kind="upload",
            title="自主修复测试",
            source_uri="",
            file_name="refine.md",
            file_sha256="ref1",
            file_bytes=b"data",
            parsed_markdown="## Page 1\n\ndata",
            created_by="researcher",
            status="running",
        )
        settings = db.load_model_settings(conn, include_secret=True)
        conn.commit()

    audit_calls = 0

    def _refine_runner(prompt: str, schema: dict, sandbox_setup, s: dict, *, stage: str = "agent"):
        nonlocal audit_calls
        if stage == "material_extract":
            doc = sample_three_layer("自主修复测试")
            doc["source_meta"] = {
                "original_title": "Original Paper",
                "doi": "10.1016/test",
                "year": "2024",
                "venue": "JPS",
            }
            return doc, {"stage": stage, "model": "m"}
        if stage == "material_audit":
            audit_calls += 1
            if audit_calls < 3:
                return {
                    "precision_rate": 0.90,
                    "recall_rate": 0.80,
                    "summary": f"第 {audit_calls} 次核对仍有漏项",
                    "flagged_items": [
                        {"target_id": "m1", "issue": "待核对", "page": 1, "suggested_fix": "修正"}
                    ],
                    "missed_candidates": [],
                }, {"stage": stage, "model": "m"}
            return {
                "precision_rate": 0.98,
                "recall_rate": 0.95,
                "summary": "2 轮自主修复后达标",
                "flagged_items": [],
                "missed_candidates": [],
            }, {"stage": stage, "model": "m"}
        return _fake_runner(prompt, schema, sandbox_setup, s, stage=stage)

    settings["auto_refine_rounds"] = 2
    draft2, audit2, provs2 = agent.run_material_pipeline(
        mat, dom, settings, run_options={"extract_mode": "single"}, runner=_refine_runner
    )
    assert audit_calls == 3  # initial + 2 auto-refine rounds
    assert audit2["auto_refined_rounds"] == 2
    assert draft2["source_meta"]["doi"] == "10.1016/test"
    assert len(provs2) == 6

    # auto_refine_rounds=0 disables post-audit auto-refine
    audit_calls = 0
    settings["auto_refine_rounds"] = 0
    _, audit0, provs0 = agent.run_material_pipeline(
        mat, dom, settings, run_options={"extract_mode": "single"}, runner=_refine_runner
    )
    assert audit_calls == 1
    assert audit0["auto_refined_rounds"] == 0
    assert len(provs0) == 2

    # 3. WebUI endpoint management routes: add backup, move up, toggle, delete, save runtime globals
    app = web.create_app()
    client = app.test_client()
    login_html = client.get("/login").get_data(as_text=True)
    client.post(
        "/login", data={"_csrf": _csrf(login_html), "username": "researcher", "password": "pw-test"}
    )
    rt_html = client.get("/settings?tab=runtime").get_data(as_text=True)
    res_add = client.post(
        "/settings/endpoints",
        data={
            "_csrf": _csrf(rt_html),
            "name": "备用服务 #2",
            "provider_base_url": "https://backup.example",
            "model": "gpt-6.3-backup",
            "api_key": "sk-backup-9999",
            "proxy_url": "",
            "enabled": "1",
        },
        follow_redirects=True,
    )
    body_ep = res_add.get_data(as_text=True)
    assert "备用服务 #2" in body_ep
    assert "sk-b****9999" in body_ep
    assert "2 节点主备" in body_ep

    res_rt = client.post(
        "/settings/runtime",
        data={
            "_csrf": _csrf(body_ep),
            "version": "1",
            "worker_concurrency": "4",
            "max_attempts": "5",
            "auto_refine_rounds": "2",
            "timeout_seconds": "600",
            "max_budget_usd": "2.0",
        },
        follow_redirects=True,
    )
    rt_after = res_rt.get_data(as_text=True)
    assert "4 路并行 · 最多 5 次 · 修复 2 轮" in rt_after


def test_heterogeneous_model_override_fallback_and_domain_standards(temp_pg, monkeypatch):
    # 1. Adaptive fallback when agent model_override is unsupported on backup endpoint
    monkeypatch.setattr(agent.shutil, "which", lambda _name: "/usr/bin/true")
    seen_eps: list[tuple[str, str]] = []

    def _fake_single(
        executable,
        prompt_builder,
        schema,
        sandbox_setup,
        *,
        model,
        endpoint,
        api_key,
        proxy_url,
        timeout,
        budget,
        tools,
        effort,
        system_prompt,
    ):
        seen_eps.append((endpoint, model))
        if endpoint == "https://ep1.example":
            raise agent.AgentExecutionError("AGENT_FAILED", "401 unauthorized: invalid_api_key")
        if endpoint == "https://ep2.example" and model == "claude-opus-custom":
            raise agent.AgentExecutionError(
                "AGENT_FAILED", "model_not_found: 无可用渠道 claude-opus-custom"
            )
        return (
            {"structured_output": {"ok": True}, "usage": {"input_tokens": 5}},
            {"ok": True},
            "prompt",
            "exec-fb",
            "2026-12-19T00:00:00+00:00",
            15,
        )

    monkeypatch.setattr(agent, "_invoke_single_endpoint", _fake_single)
    out, prov = agent.invoke_claude_sandbox(
        "test",
        {"type": "object"},
        lambda wd: None,
        {
            "max_attempts": 4,
            "endpoints": [
                {
                    "endpoint_id": "ep-1",
                    "name": "主节点",
                    "provider_base_url": "https://ep1.example",
                    "api_key": "sk-1",
                    "model": "claude-opus-custom",
                    "enabled": True,
                },
                {
                    "endpoint_id": "ep-2",
                    "name": "异构备用节点",
                    "provider_base_url": "https://ep2.example",
                    "api_key": "sk-2",
                    "model": "gpt-backup",
                    "enabled": True,
                },
            ],
            "agent_profiles": {
                "material_extract": {
                    "prompt_template": "extract",
                    "system_prompt": "",
                    "allowed_tools": ["Read"],
                    "effort": "",
                    "model_override": "claude-opus-custom",
                }
            },
        },
        stage="material_extract",
        sleep_fn=lambda _s: None,
    )
    assert out == {"ok": True}
    assert seen_eps == [
        ("https://ep1.example", "claude-opus-custom"),
        ("https://ep2.example", "claude-opus-custom"),
        ("https://ep2.example", "gpt-backup"),
    ]
    assert prov["endpoint_id"] == "ep-2"
    assert prov["model"] == "gpt-backup"
    assert prov["requested_model_override"] == "claude-opus-custom"
    assert prov["model_override_fallback"] is True

    # Negative: without model_override, unrecognized_model blacklists ep-1 immediately and moves to ep-2
    seen_eps.clear()

    def _fake_unrec(
        executable,
        prompt_builder,
        schema,
        sandbox_setup,
        *,
        model,
        endpoint,
        api_key,
        proxy_url,
        timeout,
        budget,
        tools,
        effort,
        system_prompt,
    ):
        seen_eps.append((endpoint, model))
        if endpoint == "https://ep1.example":
            raise agent.AgentExecutionError("AGENT_FAILED", "unrecognized_model: bad-default")
        return (
            {"structured_output": {"ok": True}, "usage": {"input_tokens": 5}},
            {"ok": True},
            "prompt",
            "exec-no-ov",
            "2026-12-19T00:00:00+00:00",
            12,
        )

    monkeypatch.setattr(agent, "_invoke_single_endpoint", _fake_unrec)
    _, prov_no_ov = agent.invoke_claude_sandbox(
        "test",
        {"type": "object"},
        lambda wd: None,
        {
            "max_attempts": 3,
            "endpoints": [
                {
                    "endpoint_id": "ep-1",
                    "name": "主节点",
                    "provider_base_url": "https://ep1.example",
                    "api_key": "sk-1",
                    "model": "bad-default",
                    "enabled": True,
                },
                {
                    "endpoint_id": "ep-2",
                    "name": "备用节点",
                    "provider_base_url": "https://ep2.example",
                    "api_key": "sk-2",
                    "model": "good-default",
                    "enabled": True,
                },
            ],
        },
        stage="material_extract",
        sleep_fn=lambda _s: None,
    )
    assert seen_eps == [
        ("https://ep1.example", "bad-default"),
        ("https://ep2.example", "good-default"),
    ]
    assert prov_no_ov["endpoint_id"] == "ep-2"

    # 2. Domain P1 standard_metrics & formulation_slots defaults, /settings/domains edit, and prompt injection
    app = web.create_app()
    client = app.test_client()
    login_html = client.get("/login").get_data(as_text=True)
    client.post(
        "/login", data={"_csrf": _csrf(login_html), "username": "researcher", "password": "pw-test"}
    )
    dom_html = client.get("/settings?tab=domains").get_data(as_text=True)
    assert "隔膜总厚度 (μm)" in dom_html
    assert "基底厚度" in dom_html
    assert "最低转矩 ML (dN·m)" in dom_html
    assert "压缩永久变形 (%)" in dom_html
    assert "穿刺落屑发生率 (%)" not in dom_html

    res_dom = client.post(
        "/settings/domains",
        data={
            "_csrf": _csrf(dom_html),
            "mode": "create",
            "domain_code": "solid-electrolyte",
            "name": "固态电解质",
            "description": "硫化物固态电解质",
            "focus_hints": "界面阻抗",
            "standard_metrics": "室温离子电导率 (mS/cm)、临界电流密度 (mA/cm^2)",
            "formulation_slots": "硫化物牌号、掺杂元素及比例、压实压力",
        },
        follow_redirects=True,
    )
    assert res_dom.status_code == 200
    assert "固态电解质" in res_dom.get_data(as_text=True)

    with db.connect() as conn:
        dom = db.get_domain(conn, "solid-electrolyte")
        mat = db.create_material(
            conn,
            domain_code="solid-electrolyte",
            material_type="paper",
            origin_kind="upload",
            title="固态电解质测试",
            source_uri="",
            file_name="se.md",
            file_sha256="se1",
            file_bytes=b"se",
            parsed_markdown="## Page 1\n\nse",
            created_by="researcher",
            status="running",
        )
        task = db.create_rd_task(
            conn,
            domain_code="solid-electrolyte",
            goal_input="提升临界电流密度",
            created_by="researcher",
        )
        settings = db.load_model_settings(conn, include_secret=True)
        conn.commit()

    captured_prompts: dict[str, str] = {}

    def _capture_runner(prompt: str, schema: dict, sandbox_setup, s: dict, *, stage: str = "agent"):
        captured_prompts[stage] = prompt
        return _fake_runner(prompt, schema, sandbox_setup, s, stage=stage)

    agent.run_material_pipeline(mat, dom, settings, runner=_capture_runner)
    agent.run_rd_plan_pipeline(task, dom, [], settings, runner=_capture_runner)
    for st in ("material_extract", "material_audit", "rd_plan"):
        assert "室温离子电导率 (mS/cm)" in captured_prompts[st]
        assert "硫化物牌号、掺杂元素及比例" in captured_prompts[st]


def test_review_fixes_no_env_fallback_three_ep_order_and_heartbeat(temp_pg, monkeypatch):
    # 1. No implicit env fallback for API keys / URLs, and creating a new endpoint without key fails
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-env-should-be-ignored")
    monkeypatch.setenv("MB_API_KEY", "sk-env-should-be-ignored")
    with db.connect() as conn:
        conn.execute(
            "UPDATE model_endpoints SET api_key_ciphertext = NULL WHERE endpoint_id = 'ep-primary'"
        )
        conn.commit()
        cfg = db.load_model_settings(conn, include_secret=True)
        assert cfg["api_key_configured"] is False
        assert cfg["api_key"] == ""
        assert cfg["endpoints"][0]["api_key_source"] == "unset"
        with pytest.raises(ValueError, match="必须填写访问密钥"):
            db.upsert_model_endpoint(
                conn,
                name="无密钥节点",
                provider_base_url="https://backup.example",
                api_key="",
                model="m-2",
                actor="researcher",
            )
        # Restore primary key for remaining assertions
        db.upsert_model_endpoint(
            conn,
            endpoint_id="ep-primary",
            name="主模型服务",
            provider_base_url="https://api.tokenkey.dev",
            api_key="sk-db-dummy1",
            model="gpt-6.3-astra",
            actor="researcher",
        )
        conn.commit()

    # 2. 3-endpoint Failover strictly visits ep-1 -> ep-2 -> ep-3 (never skips ep-2 when ep-1 fails hard)
    monkeypatch.setattr(agent.shutil, "which", lambda _name: "/usr/bin/true")
    visited: list[str] = []

    def _three_ep_single(
        executable,
        prompt_builder,
        schema,
        sandbox_setup,
        *,
        model,
        endpoint,
        api_key,
        proxy_url,
        timeout,
        budget,
        tools,
        effort,
        system_prompt,
    ):
        visited.append(endpoint)
        if endpoint == "https://ep1.example":
            raise agent.AgentExecutionError("AGENT_FAILED", "401 unauthorized")
        if endpoint == "https://ep2.example":
            raise agent.AgentExecutionError("AGENT_FAILED", "403 forbidden")
        return (
            {"structured_output": {"ok": True}, "usage": {"input_tokens": 3}},
            {"ok": True},
            "prompt",
            "exec-3",
            "2026-12-19T00:00:00+00:00",
            10,
        )

    monkeypatch.setattr(agent, "_invoke_single_endpoint", _three_ep_single)
    out, prov = agent.invoke_claude_sandbox(
        "test",
        {"type": "object"},
        lambda wd: None,
        {
            "max_attempts": 3,
            "endpoints": [
                {
                    "endpoint_id": "ep-1",
                    "name": "节点1",
                    "provider_base_url": "https://ep1.example",
                    "api_key": "sk-1",
                    "model": "m-1",
                    "enabled": True,
                },
                {
                    "endpoint_id": "ep-2",
                    "name": "节点2",
                    "provider_base_url": "https://ep2.example",
                    "api_key": "sk-2",
                    "model": "m-2",
                    "enabled": True,
                },
                {
                    "endpoint_id": "ep-3",
                    "name": "节点3",
                    "provider_base_url": "https://ep3.example",
                    "api_key": "sk-3",
                    "model": "m-3",
                    "enabled": True,
                },
            ],
        },
        sleep_fn=lambda _s: None,
    )
    assert out == {"ok": True}
    assert visited == ["https://ep1.example", "https://ep2.example", "https://ep3.example"]
    assert prov["endpoint_id"] == "ep-3"

    # 3. recover_stale_runs respects fresh heartbeat_at and exclude_run_ids, while recovering truly stale runs
    with db.connect() as conn:
        m_alive = db.create_material(
            conn,
            domain_code="separator-coating",
            material_type="paper",
            origin_kind="upload",
            title="心跳保活素材",
            source_uri="",
            file_name="alive.md",
            file_sha256="alive1",
            file_bytes=b"alive",
            parsed_markdown="## Page 1\n\nalive",
            created_by="researcher",
            status="running",
        )
        m_excl = db.create_material(
            conn,
            domain_code="separator-coating",
            material_type="paper",
            origin_kind="upload",
            title="活跃池排除素材",
            source_uri="",
            file_name="excl.md",
            file_sha256="excl1",
            file_bytes=b"excl",
            parsed_markdown="## Page 1\n\nexcl",
            created_by="researcher",
            status="running",
        )
        m_dead = db.create_material(
            conn,
            domain_code="separator-coating",
            material_type="paper",
            origin_kind="upload",
            title="真超时僵尸素材",
            source_uri="",
            file_name="dead.md",
            file_sha256="dead1",
            file_bytes=b"dead",
            parsed_markdown="## Page 1\n\ndead",
            created_by="researcher",
            status="running",
        )
        r_alive = db.enqueue_run(
            conn, "material_extract", m_alive["material_id"], m_alive["revision"], "researcher"
        )
        r_excl = db.enqueue_run(
            conn, "material_extract", m_excl["material_id"], m_excl["revision"], "researcher"
        )
        r_dead = db.enqueue_run(
            conn, "material_extract", m_dead["material_id"], m_dead["revision"], "researcher"
        )
        conn.execute(
            "UPDATE agent_runs SET state = 'running', started_at = clock_timestamp() - interval '2 hours', heartbeat_at = clock_timestamp() WHERE run_id = %s",
            (r_alive,),
        )
        conn.execute(
            "UPDATE agent_runs SET state = 'running', started_at = clock_timestamp() - interval '2 hours', heartbeat_at = clock_timestamp() - interval '2 hours' WHERE run_id IN (%s, %s)",
            (r_excl, r_dead),
        )
        recovered = db.recover_stale_runs(conn, stale_seconds=1800, exclude_run_ids={r_excl})
        assert recovered == 1
        states = {
            r["run_id"]: r["state"]
            for r in conn.execute(
                "SELECT run_id, state FROM agent_runs WHERE run_id = ANY(%s)",
                ([r_alive, r_excl, r_dead],),
            ).fetchall()
        }
        assert states == {r_alive: "running", r_excl: "running", r_dead: "failed"}
        conn.commit()


def test_library_wide_table_export_and_fast_mode(temp_pg, monkeypatch, tmp_path):
    from psycopg.types.json import Jsonb

    with db.connect() as conn:
        confirmed_draft = {
            "title": "Confirmed Separator Paper",
            "abstract_zh": "摘要",
            "source_meta": {
                "original_title": "Confirmed Separator Paper",
                "doi": "10.1016/j.jpowsour.2009.11.020",
                "year": "2010",
                "venue": "Journal of Power Sources",
            },
            "study_units": [
                {
                    "unit_id": "U1",
                    "ordinal": 1,
                    "question": "涂层对热收缩影响",
                    "design": "PE vs ACS-2",
                    "summary": "总结",
                    "limit_text": "",
                    "samples": [
                        {
                            "sample_id": "S1",
                            "name": "ACS-2",
                            "role": "treatment",
                            "composition": "Al2O3/PLSS 1:2",
                            "process_route": "表面涂覆",
                            "material_family": "无机陶瓷复合",
                        }
                    ],
                }
            ],
            "measurements": [
                {
                    "measurement_id": "M1",
                    "unit_id": "U1",
                    "sample_id": "S1",
                    "metric": "gurley_number",
                    "value_text": "210",
                    "unit": "s/100 mL",
                    "conditions": "室温",
                    "baseline_delta": "",
                    "locator_ids": ["L1"],
                },
                {
                    "measurement_id": "M2",
                    "unit_id": "U1",
                    "sample_id": "S1",
                    "metric": "电解液吸液率",
                    "value_text": "237.8",
                    "unit": "%",
                    "conditions": "",
                    "baseline_delta": "",
                    "locator_ids": ["L1"],
                },
            ],
            "findings": [],
            "locators": [
                {
                    "locator_id": "L1",
                    "page": 3,
                    "section": "Table 2",
                    "quote": "237.8",
                    "evidence_role": "supports",
                }
            ],
        }
        mat = db.create_material(
            conn,
            domain_code="separator-coating",
            material_type="paper",
            origin_kind="upload",
            title="Confirmed Separator Paper",
            source_uri="",
            file_name="confirmed.md",
            file_sha256="confirmedsha1",
            file_bytes=b"md",
            parsed_markdown="## Page 1\nJournal of Power Sources (2010)\ndoi:10.1016/j.jpowsour.2009.11.020\n",
            created_by="researcher",
            status="confirmed",
        )
        conn.execute(
            "UPDATE materials SET three_layer_draft = %s WHERE material_id = %s",
            (Jsonb(confirmed_draft), mat["material_id"]),
        )
        conn.commit()

    app = web.create_app()
    client = app.test_client()
    login_html = client.get("/login").get_data(as_text=True)
    client.post(
        "/login", data={"_csrf": _csrf(login_html), "username": "researcher", "password": "pw-test"}
    )
    res_csv = client.get("/library/export?format=csv&domain=separator-coating")
    assert res_csv.status_code == 200
    csv_body = res_csv.data.decode("utf-8-sig")
    assert "ACS-2" in csv_body
    assert "Al2O3/PLSS 1:2" in csv_body
    assert "10.1016/j.jpowsour.2009.11.020" in csv_body

    res_xlsx = client.get("/library/export?format=xlsx&domain=separator-coating")
    assert res_xlsx.status_code == 200
    assert res_xlsx.data[:2] == b"PK"

    res_evil = client.get("/library/export?format=csv&domain=sep%22;evil%0d%0a")
    assert res_evil.status_code == 200
    assert (
        res_evil.headers["Content-Disposition"]
        == 'attachment; filename="material-brain-library-sepevil.csv"'
    )

    # fast mode skips auto-refine for P2_minor missed_candidates, and metadata.json exposes page_images
    calls: list[str] = []

    def _fast_runner(prompt: str, schema: dict, sandbox_setup, s: dict, *, stage: str = "agent"):
        calls.append(stage)
        wd = tmp_path / f"sb-{len(calls)}"
        wd.mkdir(parents=True, exist_ok=True)
        sandbox_setup(wd)
        if stage == "material_extract":
            meta = json.loads((wd / "source" / "metadata.json").read_text(encoding="utf-8"))
            assert "page_images" in meta
            assert meta["page_images"] == []
            return (
                {
                    "title": "Fast Mode Paper",
                    "abstract_zh": "摘要",
                    "study_units": [
                        {
                            "unit_id": "U1",
                            "ordinal": 1,
                            "question": "q",
                            "design": "d",
                            "summary": "s",
                            "limit_text": "",
                            "samples": [],
                        }
                    ],
                    "measurements": [],
                    "findings": [],
                    "locators": [
                        {
                            "locator_id": "L1",
                            "page": 1,
                            "section": "S1",
                            "quote": "q",
                            "evidence_role": "supports",
                        }
                    ],
                },
                {"stage": stage},
            )
        return (
            {
                "precision_rate": 0.9,
                "recall_rate": 0.5,
                "summary": "fast audit",
                "flagged_items": [],
                "missed_candidates": [
                    {"description": "d", "page": 1, "quote": "q", "severity": "P2_minor"}
                ],
            },
            {"stage": stage},
        )

    with db.connect() as conn:
        dom = db.get_domain(conn, "separator-coating")
        settings = db.load_model_settings(conn, include_secret=True)
    _, audit_fast, _ = agent.run_material_pipeline(
        mat,
        dom,
        settings,
        run_options={"refine_mode": "fast"},
        runner=_fast_runner,
    )
    assert calls == ["material_extract", "material_audit"]
    assert audit_fast["auto_refined_rounds"] == 0

    # batch-import: dedup by sha256 + per-file transaction isolation
    import argparse
    import io as _io

    import pypdfium2 as pdfium

    from material_brain import __main__ as cli_main

    pdf_doc = pdfium.PdfDocument.new()
    pdf_doc.new_page(200, 200)
    pdf_buf = _io.BytesIO()
    pdf_doc.save(pdf_buf)
    valid_pdf_bytes = pdf_buf.getvalue()

    batch_dir = tmp_path / "batch_pdfs"
    batch_dir.mkdir()
    (batch_dir / "a_good.pdf").write_bytes(valid_pdf_bytes)
    (batch_dir / "b_bad.pdf").write_bytes(b"not-a-pdf")
    (batch_dir / "c_dup.pdf").write_bytes(valid_pdf_bytes)

    batch_stats = cli_main._run_batch_import(
        argparse.Namespace(
            source_dir=str(batch_dir),
            domain_code="separator-coating",
            material_type="paper",
            mode="fast",
            limit=0,
            actor="researcher",
        )
    )
    assert batch_stats == {"queued": 1, "linked_existing": 0, "skipped_dup": 1, "failed": 1}
    with db.connect() as conn:
        run_row = conn.execute(
            "SELECT r.run_options FROM agent_runs r JOIN materials m ON m.material_id = r.target_id WHERE m.file_name = 'a_good.pdf'"
        ).fetchone()
        assert run_row is not None
        assert run_row["run_options"] == {"refine_mode": "fast"}


def test_domain_taxonomy_three_principles_and_overlap_guard(temp_pg):
    # Positive: preset domains carry taxonomy group & authority_ref
    with db.connect() as conn:
        sep = db.get_domain(conn, "separator-coating")
        assert sep["name"] == "电池隔膜"
        assert sep["domain_group"] == "电化学储能"
        assert sep["authority_ref"] == "CPC H01M 50/40"

        with pytest.raises(LookupError):
            db.get_domain(conn, "medical-rubber")
        el = db.get_domain(conn, "elastomer-compound")
        assert el is not None
        assert el["name"] == "弹性体混炼胶配方"
        assert el["domain_group"] == "高分子弹性体与密封材料"
        assert el["authority_ref"] == "ASTM D2000 / ISO 37 / ISO 815 / CPC C08L 21/00"
        assert "穿刺" not in el["standard_metrics"]
        assert "ML" in el["standard_metrics"] and "M100" in el["standard_metrics"]

        # Negative (DB level): >=70% metric overlap rejected
        with pytest.raises(ValueError) as exc_info:
            db.create_domain(
                conn,
                domain_code="electrospun-separator",
                name="静电纺丝隔膜",
                standard_metrics="孔隙率, 平均孔径, 吸液率, 离子电导率, 热收缩率",
            )
        assert "重合度" in str(exc_info.value) or "同台竞技" in str(exc_info.value)

    app = web.create_app()
    client = app.test_client()
    login_html = client.get("/login").get_data(as_text=True)
    client.post(
        "/login", data={"_csrf": _csrf(login_html), "username": "researcher", "password": "pw-test"}
    )
    dom_html = client.get("/settings?tab=domains").get_data(as_text=True)

    # Positive (Web): low-overlap domain succeeds (200 OK)
    res_ok = client.post(
        "/settings/domains",
        data={
            "_csrf": _csrf(dom_html),
            "mode": "create",
            "domain_code": "cathode-material",
            "name": "正极材料",
            "domain_group": "电化学储能",
            "authority_ref": "CPC H01M 4/505",
            "description": "层状氧化物与磷酸铁锂正极材料",
            "focus_hints": "比容量、倍率性能、循环稳定性",
            "standard_metrics": "压实密度, 首次放电比容量, 倍率性能, 循环保持率",
            "formulation_slots": "前驱体组分、掺杂元素、包覆层、烧结温度",
        },
        follow_redirects=True,
    )
    assert res_ok.status_code == 200
    assert "正极材料" in res_ok.get_data(as_text=True)

    # Negative (Web): single-process duplicate domain rejected (400)
    res_dup = client.post(
        "/settings/domains",
        data={
            "_csrf": _csrf(dom_html),
            "mode": "create",
            "domain_code": "electrospun-separator",
            "name": "静电纺丝隔膜",
            "standard_metrics": "孔隙率, 平均孔径, 吸液率, 离子电导率, 热收缩率",
        },
    )
    assert res_dup.status_code == 400
    dup_body = res_dup.get_data(as_text=True)
    assert "重合度" in dup_body or "同台竞技" in dup_body


def test_material_file_bytes_ondemand_toast_loading(temp_pg):
    import io as _io

    import pypdfium2 as pdfium

    pdf_doc = pdfium.PdfDocument.new()
    pdf_doc.new_page(200, 200)
    pdf_buf = _io.BytesIO()
    pdf_doc.save(pdf_buf)
    pdf_bytes = pdf_buf.getvalue()

    with db.connect() as conn:
        mat = db.create_material(
            conn,
            domain_code="separator-coating",
            material_type="paper",
            origin_kind="upload",
            title="TOAST 按需加载测试文献",
            source_uri="",
            file_name="toast_test.pdf",
            file_sha256="toast-sha-1",
            file_bytes=pdf_bytes,
            parsed_markdown="## Page 1\n\ntest",
            created_by="researcher",
        )
        mid = mat["material_id"]

        lite = db.get_material(conn, mid)
        assert "file_bytes" not in lite
        assert lite["has_file"] is True
        assert lite["is_pdf"] is True

        full = db.get_material(conn, mid, include_bytes=True)
        assert bytes(full["file_bytes"]) == pdf_bytes

    app = web.create_app()
    client = app.test_client()
    login_html = client.get("/login").get_data(as_text=True)
    client.post(
        "/login", data={"_csrf": _csrf(login_html), "username": "researcher", "password": "pw-test"}
    )
    res = client.get(f"/sources/{mid}/file")
    assert res.status_code == 200
    assert res.data == pdf_bytes


def test_web_multifile_upload_si_pairing_and_dedup(temp_pg):
    import io as _io

    import pypdfium2 as pdfium

    def _make_pdf() -> bytes:
        doc = pdfium.PdfDocument.new()
        doc.new_page(200, 200)
        buf = _io.BytesIO()
        doc.save(buf)
        return buf.getvalue()

    main_pdf = _make_pdf()
    si_pdf = _make_pdf()

    app = web.create_app()
    client = app.test_client()
    login_html = client.get("/login").get_data(as_text=True)
    client.post(
        "/login", data={"_csrf": _csrf(login_html), "username": "researcher", "password": "pw-test"}
    )

    # 1. Batch upload with main + SI pair + second standalone file in fast mode
    sources_html = client.get("/sources?new=1").get_data(as_text=True)
    res_batch = client.post(
        "/sources",
        data={
            "_csrf": _csrf(sources_html),
            "domain_code": "separator-coating",
            "material_type": "paper",
            "refine_mode": "fast",
            "file": [
                (_io.BytesIO(main_pdf), "201.pdf"),
                (_io.BytesIO(si_pdf), "201-SI.pdf"),
                (_io.BytesIO(b"# Solo note\n\nContent"), "202.md"),
            ],
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert res_batch.status_code == 200
    body = res_batch.get_data(as_text=True)
    assert "批量上传完成" in body
    assert "自动跳过重复" not in body

    with db.connect() as conn:
        assert (
            conn.execute(
                "SELECT material_id FROM materials WHERE file_name = '201-SI.pdf'"
            ).fetchone()
            is None
        )
        m201_row = conn.execute(
            "SELECT material_id FROM materials WHERE file_name = '201.pdf'"
        ).fetchone()
        assert m201_row is not None
        m201 = db.get_material(conn, m201_row["material_id"])
        assert "Supporting Information: 201-SI.pdf Page 1" in m201["parsed_markdown"]
        assert m201["reference_payload"]["si_file_name"] == "201-SI.pdf"
        run_201 = db.latest_run(conn, "material_extract", m201["material_id"])
        assert run_201 is not None
        assert run_201["run_options"] == {"refine_mode": "fast"}

    # 2. Re-uploading identical single file redirects to duplicate warning instead of creating duplicate
    res_dup = client.post(
        "/sources",
        data={
            "_csrf": _csrf(sources_html),
            "domain_code": "separator-coating",
            "material_type": "paper",
            "file": (_io.BytesIO(main_pdf), "201-copy.pdf"),
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert res_dup.status_code == 200
    assert "已自动跳过重复导入" in res_dup.get_data(as_text=True)


def test_domain_symmetric_overlap_and_override(temp_pg):
    import pytest

    with db.connect() as conn:
        # Small 3-metric candidate overlapping 100% with separator-coating -> blocked by default
        with pytest.raises(ValueError, match="对称重合度"):
            db.create_domain(
                conn,
                "packaging-film",
                "包装薄膜",
                standard_metrics="孔隙率 (%)、拉伸强度 (MPa)、热收缩率 (%)",
            )
        # Broad 12-metric candidate that subsumes a 3-metric domain -> also blocked symmetrically
        db.create_domain(
            conn,
            "narrow-film",
            "光学基膜",
            standard_metrics="雾度 (%)、透光率 (%)、拉伸强度 (MPa)、断裂伸长率 (%)",
        )
        with pytest.raises(ValueError, match="对称重合度"):
            db.create_domain(
                conn,
                "broad-film",
                "宽泛薄膜",
                standard_metrics="雾度、透光率、拉伸强度、断裂伸长率、厚度、密度、吸水率、熔点、Tg、模量",
            )
        # Explicit override allows creation
        created = db.create_domain(
            conn,
            "packaging-film",
            "包装薄膜",
            standard_metrics="孔隙率 (%)、拉伸强度 (MPa)、热收缩率 (%)",
            allow_overlap=True,
        )
        assert created["domain_code"] == "packaging-film"


def test_failed_failover_cost_recorded_in_provenance(temp_pg, monkeypatch, tmp_path: Path):
    import json as _json
    from types import SimpleNamespace

    with db.connect() as conn:
        db.upsert_model_endpoint(
            conn,
            endpoint_id="ep-primary",
            name="主节点",
            provider_base_url="https://api.example.com",
            api_key="sk-test-primary-1234",
            model="gpt-6.3-astra",
            protocol="anthropic_cli",
            actor="researcher",
        )
        mat = db.create_material(
            conn,
            domain_code="separator-coating",
            material_type="paper",
            origin_kind="upload",
            title="Failover Cost Paper",
            source_uri="",
            file_name="fail_cost.md",
            file_sha256="fail-cost-sha",
            file_bytes=b"content",
            parsed_markdown="## Page 1\n\ncontent",
            created_by="researcher",
            status="running",
        )
        db.enqueue_run(conn, "material_extract", mat["material_id"], mat["revision"], "researcher")
        conn.commit()

    real_popen = agent.subprocess.Popen

    def _fake_popen(*args, **kwargs):
        cmd = args[0] if args else []
        if not any("claude" in str(part) for part in cmd):
            return real_popen(*args, **kwargs)
        stdout_f = kwargs["stdout"]
        envelope = {
            "is_error": True,
            "subtype": "error_during_execution",
            "usage": {"input_tokens": 500, "output_tokens": 120},
            "total_cost_usd": 0.042,
        }
        stdout_f.write(_json.dumps(envelope).encode("utf-8"))
        stdout_f.flush()
        return SimpleNamespace(pid=99999, returncode=0, poll=lambda: 0, wait=lambda: 0)

    monkeypatch.setattr(agent.shutil, "which", lambda *_a, **_kw: "/usr/bin/claude")
    monkeypatch.setattr(agent.subprocess, "Popen", _fake_popen)
    monkeypatch.setattr(agent, "_stop_process", lambda *_a, **_kw: None)

    assert worker.process_next_run() is True
    with db.connect() as conn:
        run = db.latest_run(conn, "material_extract", mat["material_id"])
        assert run is not None
        assert run["state"] == "failed"
        assert isinstance(run["provenance"], list) and len(run["provenance"]) == 1
        assert run["provenance"][0]["total_cost_usd"] == pytest.approx(0.126)
        assert run["provenance"][0]["usage"]["input_tokens"] == 1500
        summary = db.summarize_cost_totals(conn)
        assert summary["total_cost_usd"] >= 0.126


def test_failover_fail_then_succeed_aggregates_total_cost(temp_pg, monkeypatch, tmp_path: Path):
    import json as _json
    from types import SimpleNamespace

    with db.connect() as conn:
        db.upsert_model_endpoint(
            conn,
            endpoint_id="ep-primary",
            name="主节点",
            provider_base_url="https://api.example.com",
            api_key="sk-test-primary-1234",
            model="gpt-6.3-astra",
            protocol="anthropic_cli",
            actor="researcher",
        )
        settings = db.load_model_settings(conn, include_secret=True)

    real_popen = agent.subprocess.Popen
    call_no = {"n": 0}

    def _fake_popen(*args, **kwargs):
        cmd = args[0] if args else []
        if not any("claude" in str(part) for part in cmd):
            return real_popen(*args, **kwargs)
        call_no["n"] += 1
        stdout_f = kwargs["stdout"]
        if call_no["n"] == 1:
            envelope = {
                "is_error": True,
                "subtype": "error_during_execution",
                "usage": {"input_tokens": 400, "output_tokens": 80},
                "total_cost_usd": 0.031,
            }
        else:
            envelope = {
                "is_error": False,
                "subtype": "success",
                "usage": {"input_tokens": 600, "output_tokens": 120},
                "total_cost_usd": 0.049,
                "structured_output": {"ok": True},
            }
        stdout_f.write(_json.dumps(envelope).encode("utf-8"))
        stdout_f.flush()
        return SimpleNamespace(pid=99999, returncode=0, poll=lambda: 0, wait=lambda: 0)

    monkeypatch.setattr(agent.shutil, "which", lambda *_a, **_kw: "/usr/bin/claude")
    monkeypatch.setattr(agent.subprocess, "Popen", _fake_popen)
    monkeypatch.setattr(agent, "_stop_process", lambda *_a, **_kw: None)

    out, prov = agent.invoke_claude_sandbox(
        "test",
        {"type": "object"},
        lambda wd: (wd / "source").mkdir(parents=True, exist_ok=True),
        settings,
        stage="material_extract",
        sleep_fn=lambda _s: None,
    )
    assert out == {"ok": True}
    assert prov["attempt_count"] == 2
    assert prov["usage"]["input_tokens"] == 1000
    assert prov["usage"]["output_tokens"] == 200
    assert prov["total_cost_usd"] == pytest.approx(0.08)


def test_settings_cost_ledger_and_csv_export(temp_pg):
    with db.connect() as conn:
        mat = db.create_material(
            conn,
            domain_code="separator-coating",
            material_type="paper",
            origin_kind="upload",
            title="=SUM(A1:A2) 隔膜成本审计文献",
            source_uri="",
            file_name="cost_test.pdf",
            file_sha256="cost-sha-1",
            file_bytes=None,
            parsed_markdown="## Page 1\n\ntest",
            created_by="researcher",
        )
        task = db.create_rd_task(
            conn,
            domain_code="separator-coating",
            goal_input="降低 150°C 热收缩率至 3% 以下",
            created_by="researcher",
        )
        conn.execute(
            "UPDATE rd_tasks SET title = %s WHERE task_id = %s",
            ("高耐热涂覆研发任务", task["task_id"]),
        )

        mat_prov = [
            {
                "stage": "material_extract",
                "model": "gpt-6.3-astra",
                "endpoint_name": "主节点",
                "duration_ms": 1200,
                "total_cost_usd": 0.125,
                "usage": {
                    "input_tokens": 1000,
                    "output_tokens": 400,
                    "cache_read_input_tokens": 200,
                },
            },
            {
                "stage": "material_audit",
                "model": "gpt-6.3-astra",
                "endpoint_name": "主节点",
                "duration_ms": 800,
                "total_cost_usd": 0.075,
                "usage": {
                    "input_tokens": 600,
                    "output_tokens": 250,
                    "cache_read_input_tokens": 100,
                },
            },
        ]
        rd_prov = [
            {
                "stage": "rd_plan",
                "model": "claude-opus-custom",
                "endpoint_name": "备用节点",
                "duration_ms": 1500,
                "total_cost_usd": 0.3,
                "usage": {
                    "input_tokens": 2000,
                    "output_tokens": 800,
                    "cache_read_input_tokens": 500,
                },
            }
        ]

        conn.execute(
            """
            INSERT INTO agent_runs (
                run_id, target_kind, target_id, expected_revision, state, created_by,
                started_at, completed_at, provenance
            )
            VALUES (
                'run-cost-mat-1', 'material_extract', %s, 1, 'succeeded', 'researcher',
                clock_timestamp() - interval '2 minutes', clock_timestamp(), %s::jsonb
            )
            """,
            (mat["material_id"], json.dumps(mat_prov)),
        )
        conn.execute(
            """
            INSERT INTO agent_runs (
                run_id, target_kind, target_id, expected_revision, state, created_by,
                started_at, completed_at, provenance
            )
            VALUES (
                'run-cost-rd-1', 'rd_plan', %s, 1, 'succeeded', 'researcher',
                clock_timestamp() - interval '1 minute', clock_timestamp(), %s::jsonb
            )
            """,
            (task["task_id"], json.dumps(rd_prov)),
        )
        conn.commit()

    app = web.create_app()
    client = app.test_client()
    login_html = client.get("/login").get_data(as_text=True)
    client.post(
        "/login", data={"_csrf": _csrf(login_html), "username": "researcher", "password": "pw-test"}
    )

    # 1. Full cost ledger view: 0.125 + 0.075 + 0.3 = 0.5000 USD, 3 calls, 3600 in + 1450 out tokens
    res_all = client.get("/settings?tab=costs")
    assert res_all.status_code == 200
    html_all = res_all.get_data(as_text=True)
    assert "$0.5000" in html_all
    assert "3 次" in html_all
    assert "3,600" in html_all or "3600" in html_all
    assert "1,450" in html_all or "1450" in html_all
    assert "=SUM(A1:A2) 隔膜成本审计文献" in html_all
    assert "高耐热涂覆研发任务" in html_all

    # 2. Filter by kind=rd_plan and q=高耐热
    res_rd = client.get("/settings?tab=costs&kind=rd_plan&q=%E9%AB%98%E8%80%90%E7%83%AD")
    assert res_rd.status_code == 200
    html_rd = res_rd.get_data(as_text=True)
    assert "$0.3000" in html_rd
    assert "1 次" in html_rd
    assert "高耐热涂覆研发任务" in html_rd
    assert "run-cost-mat-1" not in html_rd

    # 3. CSV audit export with formula injection protection
    res_csv = client.get("/settings/costs/export?kind=material_extract")
    assert res_csv.status_code == 200
    assert "text/csv" in res_csv.content_type
    csv_text = res_csv.data.decode("utf-8-sig")
    assert "任务ID,业务类型,状态,关联对象ID,对象标题" in csv_text
    assert "费用(USD)" in csv_text
    assert "run-cost-mat-1" in csv_text
    assert "0.2" in csv_text
    assert "'=SUM(A1:A2) 隔膜成本审计文献" in csv_text
    assert "run-cost-rd-1" not in csv_text


def test_worker_persists_partial_provenance_on_mid_pipeline_failure(temp_pg):
    with db.connect() as conn:
        mat = db.create_material(
            conn,
            domain_code="separator-coating",
            material_type="paper",
            origin_kind="upload",
            title="中途失败费用留存测试文献",
            source_uri="",
            file_name="partial_fail.pdf",
            file_sha256="partial-fail-sha-1",
            file_bytes=None,
            parsed_markdown="## Page 1\n\nPE-Al2O3 shrinkage 5% at 140 C.",
            created_by="researcher",
            status="running",
        )
        run_id = db.enqueue_run(
            conn, "material_extract", mat["material_id"], mat["revision"], "researcher"
        )
        conn.commit()

    def _partial_fail_runner(
        prompt: str, schema: dict, sandbox_setup, settings: dict, *, stage: str = "agent"
    ):
        if stage == "material_extract":
            return sample_three_layer("中途失败费用留存测试文献"), {
                "stage": "material_extract",
                "model": "gpt-6.3-astra",
                "endpoint_name": "主节点",
                "duration_ms": 1100,
                "total_cost_usd": 0.42,
                "usage": {"input_tokens": 1200, "output_tokens": 350},
            }
        if stage in ("material_insight_synth", "material_audit"):
            raise agent.AgentExecutionError("AGENT_TIMEOUT", "audit timeout")
        raise AssertionError(f"Unexpected stage: {stage}")

    assert worker.process_next_run(runner=_partial_fail_runner) is True

    with db.connect() as conn:
        run_row = conn.execute(
            "SELECT state FROM agent_runs WHERE run_id = %s", (run_id,)
        ).fetchone()
        assert run_row is not None
        assert run_row["state"] == "failed"

        ledger = db.list_cost_ledger(conn)
        assert ledger["summary"]["total_cost_usd"] == pytest.approx(0.42)
        matching = [item for item in ledger["items"] if item["run_id"] == run_id]
        assert len(matching) == 1
        assert matching[0]["state"] == "failed"
        assert matching[0]["cost_usd"] == pytest.approx(0.42)
        assert matching[0]["call_count"] == 1


def test_library_sources_and_costs_server_pagination(temp_pg):
    with db.connect() as conn:
        for i in range(1, 6):
            draft = sample_three_layer(f"分页测试文献-{i:02d}")
            draft["measurements"][0]["value_text"] = f"10.{i}"
            draft["findings"][0]["statement"] = f"分页结论-{i:02d}"
            db.create_material(
                conn,
                domain_code="separator-coating",
                material_type="paper",
                origin_kind="upload",
                title=f"分页测试文献-{i:02d}",
                source_uri="",
                file_name=f"page_{i:02d}.md",
                file_sha256=f"page-sha-{i:02d}",
                file_bytes=None,
                parsed_markdown=f"Page {i}",
                created_by="researcher",
                status="confirmed",
                three_layer_draft=draft,
            )
        for i in range(1, 6):
            run_id = db.enqueue_run(conn, "rd_plan", f"MB-RD-PG-{i:02d}", 1, "researcher")
            conn.execute(
                """
                UPDATE agent_runs
                   SET state = 'succeeded',
                       completed_at = clock_timestamp(),
                       provenance = %s::jsonb
                 WHERE run_id = %s
                """,
                (
                    '[{"stage": "rd_plan", "model": "gpt-6.3-astra", "endpoint_name": "主节点", "duration_ms": 500, "total_cost_usd": 0.10, "usage": {"input_tokens": 100, "output_tokens": 50}}]',
                    run_id,
                ),
            )
        conn.commit()

        # project_library_views on-demand view projection + pagination
        proj_m = db.project_library_views(conn, view="measurements", page=2, per_page=2)
        assert proj_m["findings"] == []
        assert len(proj_m["measurements"]) == 2
        assert proj_m["total_measurements"] >= 5
        assert proj_m["total_findings"] >= 5
        assert proj_m["page"] == 2

        proj_f = db.project_library_views(conn, view="findings", page=999, per_page=3)
        assert proj_f["measurements"] == []
        assert proj_f["top_metrics"] == []
        assert proj_f["page"] == proj_f["total_pages"]
        assert 1 <= len(proj_f["findings"]) <= 3

    app = web.create_app()
    client = app.test_client()
    login_html = client.get("/login").get_data(as_text=True)
    client.post(
        "/login", data={"_csrf": _csrf(login_html), "username": "researcher", "password": "pw-test"}
    )

    # /library pagination & filter retention
    res_lib1 = client.get("/library?view=measurements&per_page=2&page=1")
    assert res_lib1.status_code == 200
    html_lib1 = res_lib1.get_data(as_text=True)
    assert '<span class="mono">1–2</span>' in html_lib1
    assert "下一页" in html_lib1

    res_lib2 = client.get("/library?view=findings&per_page=2&page=2")
    assert res_lib2.status_code == 200
    html_lib2 = res_lib2.get_data(as_text=True)
    assert '<span class="mono">3–4</span>' in html_lib2

    # /sources pagination & lightweight count
    res_src1 = client.get("/sources?per_page=2&page=1")
    assert res_src1.status_code == 200
    html_src1 = res_src1.get_data(as_text=True)
    assert html_src1.count('<article class="card') == 2
    assert '<span class="mono">1–2</span>' in html_src1

    # /settings?tab=costs pagination: summary remains full, table is sliced, CSV export remains full
    res_cost = client.get("/settings?tab=costs&per_page=2&page=1")
    assert res_cost.status_code == 200
    html_cost = res_cost.get_data(as_text=True)
    assert "$0.5000" in html_cost
    assert "5 次" in html_cost
    assert '<span class="mono">1–2</span>' in html_cost
    assert html_cost.count('href="/tasks/MB-RD-PG-') == 2

    res_csv = client.get("/settings/costs/export")
    assert res_csv.status_code == 200
    csv_text = res_csv.data.decode("utf-8-sig")
    for i in range(1, 6):
        assert f"MB-RD-PG-{i:02d}" in csv_text


def test_static_cache_and_source_file_etag_range(temp_pg):
    payload = b"0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    with db.connect() as conn:
        mat = db.create_material(
            conn,
            domain_code="separator-coating",
            material_type="note",
            origin_kind="upload",
            title="缓存与分片测试文件",
            source_uri="",
            file_name="range_test.txt",
            file_sha256="abcdef0123456789abcdef0123456789",
            file_bytes=payload,
            parsed_markdown="range test",
            created_by="researcher",
            status="waiting_human",
        )
        conn.commit()
        mid = mat["material_id"]

    app = web.create_app()
    client = app.test_client()
    login_html = client.get("/login").get_data(as_text=True)
    # HTML keeps private, no-store and references fingerprinted static URLs
    login_res = client.get("/login")
    assert "private, no-store" in login_res.headers.get("Cache-Control", "")
    assert "/static/style.css?v=" in login_html

    # Static asset cache + ETag + 304
    css_res = client.get("/static/style.css")
    assert css_res.status_code == 200
    assert css_res.headers.get("Cache-Control") == "public, max-age=86400"
    css_etag = css_res.headers.get("ETag")
    assert css_etag
    css_304 = client.get("/static/style.css", headers={"If-None-Match": css_etag})
    assert css_304.status_code == 304
    assert css_304.headers.get("Cache-Control") == "public, max-age=86400"

    client.post(
        "/login", data={"_csrf": _csrf(login_html), "username": "researcher", "password": "pw-test"}
    )

    # /sources/<id>/file ETag, Cache-Control, 304, and Range
    f_res = client.get(f"/sources/{mid}/file")
    assert f_res.status_code == 200
    assert f_res.data == payload
    assert f_res.headers.get("Cache-Control") == "private, max-age=3600"
    assert f_res.headers.get("Accept-Ranges") == "bytes"
    f_etag = f_res.headers.get("ETag")
    assert f_etag and "abcdef0123456789abcdef0123456789-view2" in f_etag

    f_raw = client.get(f"/sources/{mid}/file?raw=1")
    assert f_raw.status_code == 200
    assert "abcdef0123456789abcdef0123456789-raw" in (f_raw.headers.get("ETag") or "")

    f_304 = client.get(f"/sources/{mid}/file", headers={"If-None-Match": f_etag})
    assert f_304.status_code == 304
    assert f_304.headers.get("Cache-Control") == "private, max-age=3600"

    f_206 = client.get(f"/sources/{mid}/file", headers={"Range": "bytes=0-9"})
    assert f_206.status_code == 206
    assert f_206.data == b"0123456789"
    assert f_206.headers.get("Content-Range") == f"bytes 0-9/{len(payload)}"

    f_416 = client.get(f"/sources/{mid}/file", headers={"Range": "bytes=999-1005"})
    assert f_416.status_code == 416


def test_p2_library_cache_invalidation_indexes_and_lazy_pdf(temp_pg, monkeypatch):
    with db.connect() as conn:
        # 1. Verify P2 indexes exist
        idx_names = {
            r["indexname"]
            for r in conn.execute(
                "SELECT indexname FROM pg_indexes WHERE schemaname = 'public'"
            ).fetchall()
        }
        assert "idx_materials_status_updated" in idx_names
        assert "idx_materials_confirmed_at" in idx_names
        assert "idx_agent_runs_completed" in idx_names

        # 2. Seed confirmed material and verify cache hit + invalidation on mutation
        draft = sample_three_layer("缓存失效测试文献")
        mat = db.create_material(
            conn,
            domain_code="separator-coating",
            material_type="paper",
            origin_kind="upload",
            title="缓存失效测试文献",
            source_uri="",
            file_name="cache_test.pdf",
            file_sha256="cache-test-sha-1",
            file_bytes=b"%PDF-1.4\n%%EOF\n",
            parsed_markdown="Page 1",
            created_by="researcher",
            status="confirmed",
            three_layer_draft=draft,
        )
        conn.commit()
        mid = mat["material_id"]

        build_calls = 0
        orig_build = db._build_library_base_projection

        def _counting_build(*args, **kwargs):
            nonlocal build_calls
            build_calls += 1
            return orig_build(*args, **kwargs)

        monkeypatch.setattr(db, "_build_library_base_projection", _counting_build)

        p1 = db.project_library_views(conn, view="measurements", page=1, per_page=50)
        p2 = db.project_library_views(conn, view="measurements", page=1, per_page=50)
        assert build_calls == 1
        assert p1["total_measurements"] == p2["total_measurements"]

        # Mutate via soft_delete -> watermark changes -> cache misses and rebuilds
        db.soft_delete_material(conn, mid, actor="researcher")
        conn.commit()
        p3 = db.project_library_views(conn, view="measurements", page=1, per_page=50)
        assert build_calls == 2
        assert p3["total_measurements"] == p1["total_measurements"] - len(draft["measurements"])

        # Restore -> watermark changes again
        db.restore_material(conn, mid, actor="researcher")
        conn.commit()
        p4 = db.project_library_views(conn, view="measurements", page=1, per_page=50)
        assert build_calls == 3
        assert p4["total_measurements"] == p1["total_measurements"]

    # 3. Verify /sources/<id> renders lazy PDF placeholder instead of eager iframe src
    app = web.create_app()
    client = app.test_client()
    login_html = client.get("/login").get_data(as_text=True)
    client.post(
        "/login", data={"_csrf": _csrf(login_html), "username": "researcher", "password": "pw-test"}
    )
    detail_html = client.get(f"/sources/{mid}").get_data(as_text=True)
    assert 'id="pdf-lazy-hint"' in detail_html
    assert 'id="btn-load-pdf"' in detail_html
    assert 'id="pdf-evidence-banner"' in detail_html
    assert 'id="pdf-page-viewer"' in detail_html
    assert f'data-pdf-page-base="/sources/{mid}/page"' in detail_html
    assert f'src="/sources/{mid}/file#' not in detail_html


def test_confirmed_source_detail_tabbed_reading_and_on_demand_edit(temp_pg):
    with db.connect() as conn:
        draft = sample_three_layer("已入库阅读视图重构测试")
        pdf_mat = db.create_material(
            conn,
            domain_code="separator-coating",
            material_type="paper",
            origin_kind="upload",
            title="已入库PDF阅读视图",
            source_uri="",
            file_name="tab_ux.pdf",
            file_sha256="tab-ux-pdf-sha",
            file_bytes=b"%PDF-1.4\n%%EOF\n",
            parsed_markdown="Page 1",
            created_by="researcher",
            status="confirmed",
            three_layer_draft=draft,
            audit_report={
                "schema_valid": True,
                "precision_rate": 1.0,
                "recall_rate": 1.0,
                "summary": "核对通过",
                "flagged_items": [],
                "missed_candidates": [],
            },
        )
        txt_mat = db.create_material(
            conn,
            domain_code="separator-coating",
            material_type="note",
            origin_kind="upload",
            title="已入库纯文本阅读视图",
            source_uri="",
            file_name="tab_ux.md",
            file_sha256="tab-ux-txt-sha",
            file_bytes=None,
            parsed_markdown="Page 1 text",
            created_by="researcher",
            status="confirmed",
            three_layer_draft=draft,
        )
        conn.commit()
        pdf_id = pdf_mat["material_id"]
        txt_id = txt_mat["material_id"]

    app = web.create_app()
    client = app.test_client()
    login_html = client.get("/login").get_data(as_text=True)
    client.post(
        "/login", data={"_csrf": _csrf(login_html), "username": "researcher", "password": "pw-test"}
    )

    # Default reading view: L1/L2-A/L2-B horizontal tabs (no standalone locators tab), single-line audit caret, inline evidence jump, no edit form
    read_html = client.get(f"/sources/{pdf_id}").get_data(as_text=True)
    assert 'id="detail-tab-l1"' in read_html
    assert 'id="detail-tab-measurements"' in read_html
    assert 'id="detail-tab-findings"' in read_html
    assert 'id="detail-tab-locators"' not in read_html
    assert 'class="audit-fold-caret"' in read_html
    assert "核对详情" not in read_html
    assert '<details class="panel audit-fold" >' in read_html or (
        '<details class="panel audit-fold">' in read_html
    )
    first_page = draft["locators"][0]["page"]
    assert 'class="page-jump-chip mono"' in read_html
    assert "data-quote=" in read_html
    assert f">P{first_page}<" in read_html
    assert "jumpPdfEvidence(this)" in read_html
    assert 'name="meas_0_value_text"' not in read_html
    assert f"/sources/{pdf_id}?mode=edit" in read_html

    # On-demand edit mode (?mode=edit) renders confirmed edit form
    edit_html = client.get(f"/sources/{pdf_id}?mode=edit").get_data(as_text=True)
    assert 'id="src-confirmed-hitl-direct"' in edit_html
    assert 'name="meas_0_value_text"' in edit_html

    # Non-PDF source shows page badges without PDF jump button
    txt_html = client.get(f"/sources/{txt_id}").get_data(as_text=True)
    assert "jumpPdfEvidence" not in txt_html
    assert f">P{first_page}<" in txt_html


def test_neutralize_pdf_open_action_and_page_labels():
    sample_pdf = (
        b"%PDF-1.4\n1 0 obj\n"
        b"<< /Type /Catalog /PageMode/UseOutlines /OpenAction[3 0 R /FitH 800] /PageLabels 4 0 R >>\n"
        b"endobj\n%%EOF\n"
    )
    out = parser.neutralize_pdf_outline_pagemode(sample_pdf)
    assert len(out) == len(sample_pdf)
    assert b"/UseOutlines" not in out
    assert b"/PageMode /UseNone" in out
    assert b"/OpenAction" not in out
    assert b"/OpenActOff" in out
    assert b"/PageLabels" not in out
    assert b"/PageLblOff" in out


def test_source_pdf_single_page_png_cache_and_bounds(temp_pg):
    import io as _io

    import pypdfium2 as pdfium

    doc = pdfium.PdfDocument.new()
    doc.new_page(200, 300)
    doc.new_page(200, 300)
    buf = _io.BytesIO()
    doc.save(buf)
    pdf_bytes = buf.getvalue()
    sha = parser.sha256_bytes(pdf_bytes)

    with db.connect() as conn:
        mat = db.create_material(
            conn,
            domain_code="separator-coating",
            material_type="paper",
            origin_kind="upload",
            title="单页PNG渲染测试",
            source_uri="",
            file_name="two_pages.pdf",
            file_sha256=sha,
            file_bytes=pdf_bytes,
            parsed_markdown="Page 1\nPage 2",
            created_by="researcher",
            status="confirmed",
            three_layer_draft=sample_three_layer("单页PNG渲染测试"),
        )
        conn.commit()
        mid = mat["material_id"]

    app = web.create_app()
    client = app.test_client()
    login_html = client.get("/login").get_data(as_text=True)
    client.post(
        "/login", data={"_csrf": _csrf(login_html), "username": "researcher", "password": "pw-test"}
    )

    res1 = client.get(f"/sources/{mid}/page/2.png")
    assert res1.status_code == 200
    assert res1.mimetype == "image/png"
    assert res1.data[:8] == b"\x89PNG\r\n\x1a\n"
    assert res1.headers.get("X-PDF-Page-Count") == "2"
    assert res1.headers.get("Cache-Control") == "private, max-age=3600"
    etag = res1.headers.get("ETag")
    assert etag and f"{sha}-p2-s2" in etag

    res_304 = client.get(f"/sources/{mid}/page/2.png", headers={"If-None-Match": etag})
    assert res_304.status_code == 304

    res_oob = client.get(f"/sources/{mid}/page/3.png")
    assert res_oob.status_code == 404


def test_expert_note_and_evidence_basis_library_filter_and_inline_edit(temp_pg):
    expert_draft = {
        "title": "EPDM 助剂相互作用专家笔记",
        "abstract_zh": "归纳炭黑、白炭黑与硫化体系的定性相互作用机理。",
        "study_units": [
            {
                "unit_id": "u1",
                "ordinal": 1,
                "question": "炭黑与促进剂的竞争吸附规律是什么？",
                "design": "专家机理总结",
                "summary": "高比表面积炭黑吸附极性促进剂并延长焦烧时间。",
                "limit_text": "非必然单调，视表面化学而定。",
                "samples": [],
            }
        ],
        "measurements": [],
        "findings": [
            {
                "finding_id": "f-mech",
                "unit_id": "u1",
                "relation_to_l1": "supports",
                "statement": "炭黑表面官能团吸附极性促进剂会降低有效促进剂浓度。",
                "conditions": "硫磺硫化 EPDM",
                "assessment": "supported_limited",
                "assessment_rationale": "专家机理先验",
                "evidence_basis": "mechanistic_prior",
                "measurement_ids": [],
                "locator_ids": ["l1"],
            }
        ],
        "locators": [
            {
                "locator_id": "l1",
                "page": 1,
                "section": "3.1 炭黑与促进剂",
                "quote": "炭黑吸附极性促进剂",
                "evidence_role": "supports",
            }
        ],
    }

    # Legacy paper draft without explicit evidence_basis:
    # f1 has measurement_ids -> inferred "experimental"
    # f2 has empty measurement_ids -> inferred "literature_review"
    legacy_paper = sample_three_layer("存量实测与综述论文")
    legacy_paper["findings"].append(
        {
            "finding_id": "f2",
            "unit_id": "u1",
            "relation_to_l1": "qualifies",
            "statement": "文献普遍认为过厚陶瓷涂层会降低孔隙连通性。",
            "conditions": "综述归纳",
            "assessment": "supported_limited",
            "assessment_rationale": "文献综述归纳",
            "measurement_ids": [],
            "locator_ids": ["l1"],
        }
    )

    with db.connect() as conn:
        m_exp = db.create_material(
            conn,
            domain_code="elastomer-compound",
            material_type="expert_note",
            origin_kind="upload",
            title=expert_draft["title"],
            source_uri="",
            file_name="dr_wu.docx",
            file_sha256="sha-expert-note-1",
            file_bytes=b"docx",
            parsed_markdown="## Page 1\n\n### 三、填料\n\n炭黑吸附极性促进剂",
            created_by="researcher",
            status="confirmed",
            three_layer_draft=expert_draft,
        )
        m_leg = db.create_material(
            conn,
            domain_code="separator-coating",
            material_type="paper",
            origin_kind="upload",
            title=legacy_paper["title"],
            source_uri="",
            file_name="legacy.pdf",
            file_sha256="sha-legacy-paper-1",
            file_bytes=b"%PDF-1.4",
            parsed_markdown="## Page 1\n\nLegacy paper",
            created_by="researcher",
            status="confirmed",
            three_layer_draft=legacy_paper,
        )
        conn.commit()
        exp_id = m_exp["material_id"]
        leg_id = m_leg["material_id"]

    app = web.create_app()
    client = app.test_client()
    login_html = client.get("/login").get_data(as_text=True)
    client.post(
        "/login", data={"_csrf": _csrf(login_html), "username": "researcher", "password": "pw-test"}
    )

    # 1. Science library findings view displays inferred & explicit evidence_basis and filters accurately
    all_f_html = client.get("/library?view=findings").get_data(as_text=True)
    assert "机理/经验先验" in all_f_html
    assert "实测支撑" in all_f_html
    assert "文献综述归纳" in all_f_html

    mech_html = client.get("/library?view=findings&evidence_basis=mechanistic_prior").get_data(
        as_text=True
    )
    assert "炭黑表面官能团吸附极性促进剂" in mech_html
    assert "Al2O3 涂层显著抑制 PE 隔膜高温热收缩" not in mech_html
    assert "文献普遍认为过厚陶瓷涂层" not in mech_html

    exp_html = client.get("/library?view=findings&evidence_basis=experimental").get_data(
        as_text=True
    )
    assert "Al2O3 涂层显著抑制 PE 隔膜高温热收缩" in exp_html
    assert "炭黑表面官能团吸附极性促进剂" not in exp_html

    rev_html = client.get("/library?view=findings&evidence_basis=literature_review").get_data(
        as_text=True
    )
    assert "文献普遍认为过厚陶瓷涂层" in rev_html
    assert "炭黑表面官能团吸附极性促进剂" not in rev_html

    # 2. Source detail read view & edit view expose evidence_basis and persist edits
    detail_html = client.get(f"/sources/{exp_id}").get_data(as_text=True)
    assert "专家笔记/机理经验" in detail_html
    assert "机理/经验先验" in detail_html

    edit_html = client.get(f"/sources/{leg_id}?mode=edit").get_data(as_text=True)
    assert 'name="find_0_evidence_basis"' in edit_html
    assert 'name="find_1_evidence_basis"' in edit_html

    csrf_tok = _csrf(edit_html)
    res_edit = client.post(
        f"/sources/{leg_id}/confirm",
        data={
            "_csrf": csrf_tok,
            "edit_mode": "structured",
            "title": legacy_paper["title"],
            "abstract_zh": legacy_paper["abstract_zh"],
            "unit_0_question": legacy_paper["study_units"][0]["question"],
            "unit_0_design": legacy_paper["study_units"][0]["design"],
            "unit_0_summary": legacy_paper["study_units"][0]["summary"],
            "unit_0_limit_text": legacy_paper["study_units"][0]["limit_text"],
            "meas_0_metric": legacy_paper["measurements"][0]["metric"],
            "meas_0_value_text": legacy_paper["measurements"][0]["value_text"],
            "meas_0_unit": legacy_paper["measurements"][0]["unit"],
            "meas_0_baseline_delta": legacy_paper["measurements"][0]["baseline_delta"],
            "meas_0_conditions": legacy_paper["measurements"][0]["conditions"],
            "find_0_relation_to_l1": "supports",
            "find_0_statement": legacy_paper["findings"][0]["statement"],
            "find_0_conditions": legacy_paper["findings"][0]["conditions"],
            "find_0_evidence_basis": "experimental",
            "find_0_assessment": "supported",
            "find_0_assessment_rationale": legacy_paper["findings"][0]["assessment_rationale"],
            "find_1_relation_to_l1": "qualifies",
            "find_1_statement": legacy_paper["findings"][1]["statement"],
            "find_1_conditions": legacy_paper["findings"][1]["conditions"],
            "find_1_evidence_basis": "mechanistic_prior",
            "find_1_assessment": "supported_limited",
            "find_1_assessment_rationale": legacy_paper["findings"][1]["assessment_rationale"],
            "loc_0_page": "2",
            "loc_0_section": "3.1",
            "loc_0_quote": legacy_paper["locators"][0]["quote"],
        },
        follow_redirects=False,
    )
    assert res_edit.status_code == 303

    # Updated finding now appears under mechanistic_prior filter
    mech_after = client.get("/library?view=findings&evidence_basis=mechanistic_prior").get_data(
        as_text=True
    )
    assert "文献普遍认为过厚陶瓷涂层" in mech_after

    # Negative: invalid evidence_basis via direct edit rejected (400)
    res_bad = client.post(
        f"/sources/{leg_id}/edit",
        data={
            "_csrf": csrf_tok,
            "edit_mode": "structured",
            "title": legacy_paper["title"],
            "abstract_zh": legacy_paper["abstract_zh"],
            "find_0_evidence_basis": "invalid_basis",
        },
    )
    assert res_bad.status_code == 400


def test_global_sha_dedup_multidomain_cache_watermark_and_restore_guard(temp_pg, tmp_path):
    import argparse
    import io as _io

    import pypdfium2 as pdfium

    from material_brain import __main__ as cli_main
    from material_brain import export as mb_export

    with db.connect() as conn:
        db.create_domain(
            conn,
            domain_code="solid-electrolyte",
            name="固态电解质",
            domain_group="电化学储能",
            authority_ref="CPC H01M 10/0562",
            description="无机氧化物/硫化物/聚合物固态电解质体系",
            focus_hints="关注室温离子电导率、电化学窗口、临界电流密度",
            standard_metrics="室温离子电导率 (mS/cm)、活化能 (eV)、临界电流密度 (mA/cm²)、电化学窗口 (V)",
            formulation_slots="电解质化学式、掺杂元素、烧结温度与时间",
        )
        conn.commit()

    app = web.create_app()
    client = app.test_client()
    login_html = client.get("/login").get_data(as_text=True)
    client.post(
        "/login",
        data={"_csrf": _csrf(login_html), "username": "researcher", "password": "pw-test"},
    )
    sources_html = client.get("/sources").get_data(as_text=True)
    csrf_tok = _csrf(sources_html)

    # 1. Upload a text material in separator-coating
    raw_content = "跨领域共享素材正文：陶瓷纳米颗粒修饰聚烯烃与固态电解质界面稳定性研究。"
    res_create = client.post(
        "/sources",
        data={
            "_csrf": csrf_tok,
            "domain_code": "separator-coating",
            "material_type": "paper",
            "title": "界面改性共享论文",
            "raw_text": raw_content,
        },
        follow_redirects=False,
    )
    assert res_create.status_code == 303
    mid = res_create.headers["Location"].rstrip("/").split("/")[-1]

    with db.connect() as conn:
        mat = db.get_material(conn, mid)
        assert mat["domain_code"] == "separator-coating"
        assert mat["domain_codes"] == ["separator-coating"]
        assert mat["domain_names"] == ["电池隔膜"]
        runs_before = conn.execute(
            "SELECT COUNT(*) AS n FROM agent_runs WHERE target_id = %s", (mid,)
        ).fetchone()["n"]
        assert runs_before == 1

    # 2. Re-uploading same SHA into SAME domain skips as dup (no new material, no new run)
    res_same_dup = client.post(
        "/sources",
        data={
            "_csrf": csrf_tok,
            "domain_code": "separator-coating",
            "material_type": "paper",
            "raw_text": raw_content,
        },
        follow_redirects=False,
    )
    assert res_same_dup.status_code == 303
    assert f"msg=dup&dup_id={mid}" in res_same_dup.headers["Location"]

    # 3. Re-uploading same SHA into DIFFERENT domain links zero-cost without creating new run
    res_cross_link = client.post(
        "/sources",
        data={
            "_csrf": csrf_tok,
            "domain_code": "solid-electrolyte",
            "material_type": "paper",
            "raw_text": raw_content,
        },
        follow_redirects=False,
    )
    assert res_cross_link.status_code == 303
    assert f"msg=linked_existing&linked_id={mid}" in res_cross_link.headers["Location"]
    linked_page = client.get(res_cross_link.headers["Location"]).get_data(as_text=True)
    assert "已零模型费用自动关联至" in linked_page

    with db.connect() as conn:
        mat2 = db.get_material(conn, mid)
        assert mat2["domain_code"] == "separator-coating"
        assert mat2["domain_codes"] == ["separator-coating", "solid-electrolyte"]
        assert mat2["domain_names"] == ["电池隔膜", "固态电解质"]
        runs_after = conn.execute(
            "SELECT COUNT(*) AS n FROM agent_runs WHERE target_id = %s", (mid,)
        ).fetchone()["n"]
        assert runs_after == 1

        # list_materials_page must not duplicate rows when no domain filter is active
        all_page = db.list_materials_page(conn, query="界面改性共享论文")
        assert all_page["total"] == 1
        assert len(all_page["items"]) == 1
        assert all_page["items"][0]["domain_codes"] == ["separator-coating", "solid-electrolyte"]

        # Filtering by EITHER domain returns the material
        se_page = db.list_materials_page(
            conn, domain_code="solid-electrolyte", query="界面改性共享论文"
        )
        assert se_page["total"] == 1
        assert se_page["items"][0]["material_id"] == mid

    # 4. Detail page domain management: detach non-primary allowed, detach primary rejected (400)
    res_detach_primary = client.post(
        f"/sources/{mid}/domains",
        data={
            "_csrf": csrf_tok,
            "action": "detach",
            "domain_code": "separator-coating",
        },
    )
    assert res_detach_primary.status_code == 400
    assert "不能移除素材的主领域" in res_detach_primary.get_data(as_text=True)

    res_detach_sec = client.post(
        f"/sources/{mid}/domains",
        data={
            "_csrf": csrf_tok,
            "action": "detach",
            "domain_code": "solid-electrolyte",
        },
        follow_redirects=False,
    )
    assert res_detach_sec.status_code == 303
    assert "msg=domain_detached" in res_detach_sec.headers["Location"]

    # 5. Library cache watermark invalidation on attach/detach + export full domain names
    draft = sample_three_layer("界面改性共享论文")
    with db.connect() as conn:
        conn.execute(
            """
            UPDATE materials
               SET three_layer_draft = %s, status = 'confirmed',
                   confirmed_by = 'researcher', confirmed_at = clock_timestamp(),
                   revision = revision + 1, updated_at = clock_timestamp()
             WHERE material_id = %s
            """,
            (json.dumps(draft), mid),
        )
        conn.commit()

        # Populate library cache for solid-electrolyte (currently 0 measurements)
        proj_before = db.project_library_views(conn, domain_code="solid-electrolyte")
        assert proj_before["total_measurements"] == 0
        wm_before = db._library_cache_watermark(conn)

        # Attach solid-electrolyte via Web POST /sources/<id>/domains
    res_attach_web = client.post(
        f"/sources/{mid}/domains",
        data={
            "_csrf": csrf_tok,
            "action": "attach",
            "domain_code": "solid-electrolyte",
        },
        follow_redirects=False,
    )
    assert res_attach_web.status_code == 303
    assert "msg=domain_attached" in res_attach_web.headers["Location"]

    with db.connect() as conn:
        wm_after = db._library_cache_watermark(conn)
        assert wm_after != wm_before
        proj_after = db.project_library_views(conn, domain_code="solid-electrolyte")
        assert proj_after["total_measurements"] >= 1
        assert proj_after["measurements"][0]["domain_names"] == ["电池隔膜", "固态电解质"]

        # Export wide table shows all linked domain names
        headers, rows = mb_export.build_library_wide_table(conn, domain_code="solid-electrolyte")
        domain_col_idx = headers.index("领域")
        assert any(r[domain_col_idx] == "电池隔膜、固态电解质" for r in rows)

    # Library HTML renders multi-domain badges on both views
    lib_meas_html = client.get("/library?view=measurements&domain=solid-electrolyte").get_data(
        as_text=True
    )
    assert "+ 固态电解质" in lib_meas_html
    lib_find_html = client.get("/library?view=findings&domain=solid-electrolyte").get_data(
        as_text=True
    )
    assert "+ 固态电解质" in lib_find_html

    # Multi-file Web batch upload mixing new + cross-domain linked + same-domain dup
    res_batch = client.post(
        "/sources",
        data={
            "_csrf": csrf_tok,
            "domain_code": "solid-electrolyte",
            "material_type": "paper",
            "file": [
                (_io.BytesIO(raw_content.encode("utf-8")), "already_in_se.md"),
                (_io.BytesIO(b"brand-new-se-only-content"), "new_se.md"),
            ],
        },
        content_type="multipart/form-data",
        follow_redirects=False,
    )
    assert res_batch.status_code == 303
    assert "msg=batch_uploaded&queued=1&linked=0&skipped=1" in res_batch.headers["Location"]

    with db.connect() as conn:
        # Detach immediately invalidates cache again
        db.detach_material_domain(conn, mid, "solid-electrolyte")
        conn.commit()
        proj_detached = db.project_library_views(conn, domain_code="solid-electrolyte")
        assert proj_detached["total_measurements"] == 0

    # Batch upload with cross-domain link (after detaching solid-electrolyte from mid)
    res_batch2 = client.post(
        "/sources",
        data={
            "_csrf": csrf_tok,
            "domain_code": "solid-electrolyte",
            "material_type": "paper",
            "file": [
                (_io.BytesIO(raw_content.encode("utf-8")), "cross_link_me.md"),
                (_io.BytesIO(b"brand-new-se-only-content"), "dup_in_se.md"),
                (_io.BytesIO(b"another-brand-new-doc"), "new_se_2.md"),
            ],
        },
        content_type="multipart/form-data",
        follow_redirects=False,
    )
    assert res_batch2.status_code == 303
    assert "msg=batch_uploaded&queued=1&linked=1&skipped=1" in res_batch2.headers["Location"]
    batch2_html = client.get(res_batch2.headers["Location"]).get_data(as_text=True)
    assert "零费用跨领域关联" in batch2_html

    # 6. CLI batch-import cross-domain zero-cost link + same-domain dup
    pdf_doc = pdfium.PdfDocument.new()
    pdf_doc.new_page(200, 200)
    pdf_buf = _io.BytesIO()
    pdf_doc.save(pdf_buf)
    pdf_bytes = pdf_buf.getvalue()

    cli_dir = tmp_path / "cli_cross_domain"
    cli_dir.mkdir()
    (cli_dir / "shared.pdf").write_bytes(pdf_bytes)

    stats1 = cli_main._run_batch_import(
        argparse.Namespace(
            source_dir=str(cli_dir),
            domain_code="separator-coating",
            material_type="paper",
            mode="fast",
            limit=0,
            actor="researcher",
        )
    )
    assert stats1 == {"queued": 1, "linked_existing": 0, "skipped_dup": 0, "failed": 0}

    stats2 = cli_main._run_batch_import(
        argparse.Namespace(
            source_dir=str(cli_dir),
            domain_code="solid-electrolyte",
            material_type="paper",
            mode="fast",
            limit=0,
            actor="researcher",
        )
    )
    assert stats2 == {"queued": 0, "linked_existing": 1, "skipped_dup": 0, "failed": 0}

    stats3 = cli_main._run_batch_import(
        argparse.Namespace(
            source_dir=str(cli_dir),
            domain_code="solid-electrolyte",
            material_type="paper",
            mode="fast",
            limit=0,
            actor="researcher",
        )
    )
    assert stats3 == {"queued": 0, "linked_existing": 0, "skipped_dup": 1, "failed": 0}

    # 7. Soft-delete & restore SHA conflict guard (returns 400 ValueError instead of 500 UniqueViolation)
    with db.connect() as conn:
        db.soft_delete_material(conn, mid, actor="researcher")
        conn.commit()

    # Upload identical content again after soft-delete -> succeeds as new active material
    res_reupload = client.post(
        "/sources",
        data={
            "_csrf": csrf_tok,
            "domain_code": "separator-coating",
            "material_type": "paper",
            "title": "重新上传的同内容素材",
            "raw_text": raw_content,
        },
        follow_redirects=False,
    )
    assert res_reupload.status_code == 303
    new_mid = res_reupload.headers["Location"].rstrip("/").split("/")[-1]
    assert new_mid != mid

    # Restoring old soft-deleted material now conflicts -> friendly HTTP 400
    res_restore_conflict = client.post(
        f"/sources/{mid}/restore",
        data={"_csrf": csrf_tok},
    )
    assert res_restore_conflict.status_code == 400
    assert "无法恢复" in res_restore_conflict.get_data(as_text=True)

    # Soft-deleting conflicting material lets old material restore cleanly
    with db.connect() as conn:
        conn.execute(
            "UPDATE materials SET status = 'waiting_human' WHERE material_id = %s", (new_mid,)
        )
        db.soft_delete_material(conn, new_mid, actor="researcher")
        restored = db.restore_material(conn, mid, actor="researcher")
        conn.commit()
        assert restored["status"] == "confirmed"


def test_rd_task_cross_domain_reference_retrieval_and_ui_passthrough(temp_pg):
    with db.connect() as conn:
        db.create_domain(
            conn,
            domain_code="solid-electrolyte",
            name="固态电解质",
            domain_group="电化学储能",
            authority_ref="CPC H01M 10/0562",
            description="无机氧化物与硫化物固态电解质",
            focus_hints="关注室温离子电导率、界面阻抗、临界电流密度",
            standard_metrics="室温离子电导率 (mS/cm)、界面阻抗 (Ω·cm²)、临界电流密度 (mA/cm²)",
            formulation_slots="固态电解质化学式、掺杂元素、烧结工艺",
        )
        # P1: confirmed in primary domain only
        p1 = db.create_material(
            conn,
            domain_code="separator-coating",
            material_type="paper",
            origin_kind="upload",
            title="主域陶瓷涂覆隔膜文献",
            source_uri="",
            file_name="p1.md",
            file_sha256="cross-p1-sha",
            file_bytes=b"p1",
            parsed_markdown="## Page 1\n\np1",
            created_by="researcher",
            status="confirmed",
            three_layer_draft=sample_three_layer("主域陶瓷涂覆隔膜文献"),
            confirmed_by="researcher",
        )
        # S1: confirmed in primary domain AND linked to reference domain (must deduplicate!)
        s1 = db.create_material(
            conn,
            domain_code="separator-coating",
            material_type="paper",
            origin_kind="upload",
            title="跨双域共挂界面文献",
            source_uri="",
            file_name="s1.md",
            file_sha256="cross-s1-sha",
            file_bytes=b"s1",
            parsed_markdown="## Page 1\n\ns1",
            created_by="researcher",
            status="confirmed",
            three_layer_draft=sample_three_layer("跨双域共挂界面文献"),
            confirmed_by="researcher",
        )
        db.attach_material_domain(conn, s1["material_id"], "solid-electrolyte", "researcher")
        # R1: confirmed in reference domain only
        r1 = db.create_material(
            conn,
            domain_code="solid-electrolyte",
            material_type="paper",
            origin_kind="upload",
            title="参考域LLZO固态电解质界面文献",
            source_uri="",
            file_name="r1.md",
            file_sha256="cross-r1-sha",
            file_bytes=b"r1",
            parsed_markdown="## Page 1\n\nr1",
            created_by="researcher",
            status="confirmed",
            three_layer_draft=sample_three_layer("参考域LLZO固态电解质界面文献"),
            confirmed_by="researcher",
        )
        # R2: unconfirmed in reference domain (must NOT be included)
        r2 = db.create_material(
            conn,
            domain_code="solid-electrolyte",
            material_type="paper",
            origin_kind="upload",
            title="未确认固态电解质草稿",
            source_uri="",
            file_name="r2.md",
            file_sha256="cross-r2-sha",
            file_bytes=b"r2",
            parsed_markdown="## Page 1\n\nr2",
            created_by="researcher",
            status="waiting_human",
            three_layer_draft=sample_three_layer("未确认固态电解质草稿"),
        )
        conn.commit()

        # Negative: unknown reference domain rejected
        with pytest.raises(LookupError):
            db.create_rd_task(
                conn,
                domain_code="separator-coating",
                goal_input="测试非法参考域",
                created_by="researcher",
                reference_domains=["non-existent-domain"],
            )

        # DB-level strict dedup & is_primary_domain annotation
        combined = db.list_confirmed_materials_for_domains(
            conn, "separator-coating", ["solid-electrolyte"]
        )
        combined_ids = [m["material_id"] for m in combined]
        assert len(combined_ids) == len(set(combined_ids)), "material_id must be strictly unique"
        assert p1["material_id"] in combined_ids
        assert s1["material_id"] in combined_ids
        assert r1["material_id"] in combined_ids
        assert r2["material_id"] not in combined_ids

        by_id = {m["material_id"]: m for m in combined}
        assert by_id[p1["material_id"]]["is_primary_domain"] is True
        assert by_id[s1["material_id"]]["is_primary_domain"] is True
        assert by_id[s1["material_id"]]["domain_codes"] == [
            "separator-coating",
            "solid-electrolyte",
        ]
        assert by_id[r1["material_id"]]["is_primary_domain"] is False
        assert by_id[r1["material_id"]]["domain_code"] == "solid-electrolyte"

    app = web.create_app()
    client = app.test_client()
    login_html = client.get("/login").get_data(as_text=True)
    client.post(
        "/login",
        data={"_csrf": _csrf(login_html), "username": "researcher", "password": "pw-test"},
    )
    tasks_html = client.get("/tasks").get_data(as_text=True)
    assert "跨领域参考知识库" in tasks_html
    csrf_tok = _csrf(tasks_html)

    # POST /tasks with duplicated & primary-included reference_domains
    res_new = client.post(
        "/tasks",
        data={
            "_csrf": csrf_tok,
            "domain_code": "separator-coating",
            "reference_domains": ["solid-electrolyte", "separator-coating", "solid-electrolyte"],
            "goal_input": "借鉴 LLZO 界面修饰思路降低 PE 隔膜 150°C 热收缩率至 <= 3%",
        },
        follow_redirects=False,
    )
    assert res_new.status_code == 303
    tid = res_new.headers["Location"].rstrip("/").split("/")[-1]

    with db.connect() as conn:
        t_row = db.get_rd_task(conn, tid)
        assert t_row["reference_domains"] == ["solid-electrolyte"]
        assert t_row["reference_domain_names"] == ["固态电解质"]
        listed = [x for x in db.list_rd_tasks(conn) if x["task_id"] == tid]
        assert len(listed) == 1
        assert listed[0]["reference_domain_names"] == ["固态电解质"]

    # Execute worker rd_plan and inspect sandbox & prompt
    observed_files: dict[str, str] = {}
    observed_prompt: list[str] = []

    def _inspect_cross_runner(prompt, schema, sandbox_setup, settings, *, stage="agent"):
        observed_prompt.append(prompt)
        with tempfile.TemporaryDirectory() as td:
            work_dir = Path(td)
            sandbox_setup(work_dir)
            src_dir = work_dir / "source"
            for p in src_dir.rglob("*"):
                if p.is_file():
                    observed_files[p.relative_to(src_dir).as_posix()] = p.read_text(
                        encoding="utf-8"
                    )
        return _fake_runner(prompt, schema, sandbox_setup, settings, stage=stage)

    assert worker.process_next_run(db.connect, runner=_inspect_cross_runner) is True

    catalog_md = observed_files["00_catalog.md"]
    assert "## 主领域素材" in catalog_md
    assert "## 跨领域参考素材" in catalog_md
    primary_sec, cross_sec = catalog_md.split("## 跨领域参考素材", 1)
    assert p1["material_id"] in primary_sec
    assert s1["material_id"] in primary_sec
    assert s1["material_id"] not in cross_sec
    assert r1["material_id"] in cross_sec
    assert "solid-electrolyte" in cross_sec

    meas_lines = observed_files["measurements.tsv"].splitlines()
    assert meas_lines[0].startswith("material_id\tdomain_code\tmeasurement_id\t")
    meas_s1_lines = [ln for ln in meas_lines[1:] if ln.startswith(f"{s1['material_id']}\t")]
    meas_r1_lines = [ln for ln in meas_lines[1:] if ln.startswith(f"{r1['material_id']}\t")]
    assert len(meas_s1_lines) == 1
    assert meas_s1_lines[0].split("\t")[1] == "separator-coating"
    assert len(meas_r1_lines) == 1
    assert meas_r1_lines[0].split("\t")[1] == "solid-electrolyte"

    find_lines = observed_files["findings.tsv"].splitlines()
    assert find_lines[0].startswith("material_id\tdomain_code\tfinding_id\t")
    find_r1_lines = [ln for ln in find_lines[1:] if ln.startswith(f"{r1['material_id']}\t")]
    assert len(find_r1_lines) == 1
    assert find_r1_lines[0].split("\t")[1] == "solid-electrolyte"

    r1_card = json.loads(observed_files[f"materials/{r1['material_id']}.json"])
    assert r1_card["domain_code"] == "solid-electrolyte"
    assert r1_card["domain_name"] == "固态电解质"
    assert r1_card["is_primary_domain"] is False

    s1_card = json.loads(observed_files[f"materials/{s1['material_id']}.json"])
    assert s1_card["domain_code"] == "separator-coating"
    assert s1_card["domain_codes"] == ["separator-coating", "solid-electrolyte"]
    assert s1_card["is_primary_domain"] is True

    meta_json = json.loads(observed_files["metadata.json"])
    assert meta_json["reference_domains"] == ["solid-electrolyte"]

    assert "success_criteria" in observed_prompt[0]
    assert "risk_boundaries" in observed_prompt[0]
    assert "固态电解质" in observed_prompt[0]

    # Detail page renders reference domain badge; lock -> feedback -> next-round link preserves reference_domains
    detail_html = client.get(f"/tasks/{tid}").get_data(as_text=True)
    assert "参考：固态电解质" in detail_html

    res_lock = client.post(f"/tasks/{tid}/lock", data={"_csrf": csrf_tok}, follow_redirects=False)
    assert res_lock.status_code == 303

    res_fb = client.post(
        f"/tasks/{tid}/feedback",
        data={"_csrf": csrf_tok, "notes": "150°C 实测热收缩率 2.8%，电导率 0.91 mS/cm。"},
        follow_redirects=False,
    )
    assert res_fb.status_code == 303
    assert worker.process_next_run(db.connect, runner=_fake_runner) is True

    detail_after_fb = client.get(f"/tasks/{tid}").get_data(as_text=True)
    assert "preset_domain=separator-coating&preset_ref_domains=solid-electrolyte" in detail_after_fb

    # Opening next-round URL pre-checks solid-electrolyte checkbox
    preset_html = client.get(
        "/tasks?preset_domain=separator-coating&preset_ref_domains=solid-electrolyte&preset_goal=下一轮验证"
    ).get_data(as_text=True)
    assert re.search(r'name="reference_domains"\s+value="solid-electrolyte"\s+checked', preset_html)


def test_pr5_xy_wide_table_export_library_search_and_sample_direct_edit(temp_pg):
    """Verify X+Y wide-table export, unit/metric unification, cross-unit sample merge, library search & sample direct edit."""
    from material_brain import export as mb_export

    app = web.create_app()
    client = app.test_client()
    login_html = client.get("/login").get_data(as_text=True)
    client.post(
        "/login",
        data={"_csrf": _csrf(login_html), "username": "researcher", "password": "pw-test"},
    )
    csrf_tok = _csrf(client.get("/sources").get_data(as_text=True))

    structured_draft = {
        "title": "EPDM 配方 X+Y 建模验证论文",
        "abstract_zh": "研究炭黑 N330 用量与硫化温度对 EPDM 撕裂、转矩与拉伸性能的影响。",
        "source_meta": {
            "original_title": "EPDM Compounding Study",
            "doi": "10.1000/epdm-xy",
            "year": "2024",
            "venue": "Rubber Chemistry",
        },
        "study_units": [
            {
                "unit_id": "u1",
                "ordinal": 1,
                "question": "流变与撕裂性能",
                "design": "固定生胶，变化填料",
                "summary": "N330 提升撕裂与转矩",
                "limit_text": "",
                "samples": [
                    {
                        "sample_id": "S1",
                        "name": "EPDM-CB50",
                        "role": "实验组",
                        "sample_type": "formulation",
                        "process_route": "硫黄硫化",
                        "material_family": "EPDM",
                        "composition": "Keltan 6950C 100 phr; N330 50 phr; 硫黄 1.5 phr",
                        "ingredients": [
                            {
                                "name": "EPDM",
                                "role": "基体生胶",
                                "grade": "Keltan 6950C",
                                "amount_text": "100",
                                "unit": "phr",
                                "is_variable": False,
                            },
                            {
                                "name": "炭黑 N330",
                                "role": "补强填料",
                                "grade": "N330",
                                "amount_text": "50",
                                "unit": "phr",
                                "is_variable": True,
                            },
                            {
                                "name": "硫黄",
                                "role": "硫化剂",
                                "grade": "",
                                "amount_text": "1.5",
                                "unit": "phr",
                                "is_variable": False,
                            },
                        ],
                        "process_params": [
                            {
                                "stage": "硫化",
                                "param": "温度",
                                "value_text": "180 → 150",
                                "unit": "°C",
                            },
                            {
                                "stage": "硫化",
                                "param": "时间",
                                "value_text": "1.25 t90",
                                "unit": "min",
                            },
                        ],
                    },
                    {
                        "sample_id": "S2",
                        "name": "EPDM-CB30",
                        "role": "对照组",
                        "sample_type": "formulation",
                        "process_route": "硫黄硫化",
                        "material_family": "EPDM",
                        "composition": "Keltan 6950C 100 phr; N330 30 phr; 硫黄 1.5 phr",
                        "ingredients": [
                            {
                                "name": "EPDM",
                                "role": "基体生胶",
                                "grade": "Keltan 6950C",
                                "amount_text": "100",
                                "unit": "phr",
                                "is_variable": False,
                            },
                            {
                                "name": "炭黑 N330",
                                "role": "补强填料",
                                "grade": "N330",
                                "amount_text": "30",
                                "unit": "phr",
                                "is_variable": True,
                            },
                        ],
                        "process_params": [
                            {"stage": "硫化", "param": "温度", "value_text": "160", "unit": "°C"}
                        ],
                    },
                ],
            },
            {
                "unit_id": "u2",
                "ordinal": 2,
                "question": "拉伸与预测验证",
                "design": "同一物理配方 S1 在另一单元复测拉伸",
                "summary": "S1 跨单元共享 sample_id",
                "limit_text": "",
                "samples": [
                    {
                        "sample_id": "S1",
                        "name": "EPDM-CB50",
                        "role": "实验组",
                        "composition": "EPDM-CB50 简写",
                    }
                ],
            },
        ],
        "measurements": [
            {
                "measurement_id": "m1",
                "unit_id": "u1",
                "sample_id": "S1",
                "metric": "撕裂强度 (N/mm)",
                "value_text": "48.5",
                "unit": "",
                "conditions": "23°C",
                "baseline_delta": "",
                "data_origin": "table_measured",
                "locator_ids": ["L1"],
            },
            {
                "measurement_id": "m2",
                "unit_id": "u1",
                "sample_id": "S2",
                "metric": "撕裂强度 (kN/m)",
                "value_text": "34",
                "unit": "kN/m",
                "conditions": "23°C",
                "baseline_delta": "",
                "data_origin": "plot_estimated",
                "locator_ids": ["L1"],
            },
            {
                "measurement_id": "m3",
                "unit_id": "u1",
                "sample_id": "S1",
                "metric": "最大转矩 MH (N·m)",
                "value_text": "2.45",
                "unit": "N·m",
                "conditions": "170°C",
                "baseline_delta": "",
                "data_origin": "table_measured",
                "locator_ids": ["L1"],
            },
            {
                "measurement_id": "m4",
                "unit_id": "u2",
                "sample_id": "S1",
                "metric": "拉伸强度",
                "value_text": "150",
                "unit": "kgf/cm²",
                "conditions": "ASTM D412",
                "baseline_delta": "",
                "data_origin": "table_measured",
                "locator_ids": ["L1"],
            },
            {
                "measurement_id": "m5",
                "unit_id": "u2",
                "sample_id": "S1",
                "metric": "正硫化时间 t90 (min)",
                "value_text": "28.97",
                "unit": "min",
                "conditions": "Arrhenius 拟合",
                "baseline_delta": "",
                "data_origin": "model_predicted",
                "locator_ids": ["L1"],
            },
        ],
        "findings": [
            {
                "finding_id": "f1",
                "unit_id": "u1",
                "relation_to_l1": "supports",
                "statement": "提高 N330 炭黑用量显著提高撕裂强度",
                "conditions": "23°C",
                "assessment": "supported",
                "assessment_rationale": "实测数据支撑",
                "evidence_basis": "experimental",
                "measurement_ids": ["m1", "m2"],
                "locator_ids": ["L1"],
            }
        ],
        "locators": [
            {
                "locator_id": "L1",
                "page": 2,
                "section": "Table 1",
                "quote": "Tear strength 48.5 N/mm vs 34 kN/m",
                "evidence_role": "supports",
            }
        ],
    }

    with db.connect() as conn:
        mat = db.create_material(
            conn,
            domain_code="elastomer-compound",
            material_type="paper",
            origin_kind="upload",
            title=structured_draft["title"],
            source_uri="",
            file_name="epdm-xy.md",
            file_sha256="sha-epdm-xy-1",
            file_bytes=b"# epdm",
            parsed_markdown="# epdm",
            created_by="researcher",
            status="confirmed",
        )
        conn.execute(
            """
            UPDATE materials
               SET three_layer_draft = %s, confirmed_by = 'researcher',
                   confirmed_at = clock_timestamp(), revision = revision + 1
             WHERE material_id = %s
            """,
            (json.dumps(structured_draft), mat["material_id"]),
        )
        conn.commit()

        # 1. X+Y Wide Table Export checks
        headers, rows = mb_export.build_library_wide_table(conn, domain_code="elastomer-compound")
        # Cross-unit S1 is merged into 1 row -> total 2 sample rows (S1, S2), NOT 3!
        mat_rows = [r for r in rows if r[headers.index("素材ID")] == mat["material_id"]]
        assert len(mat_rows) == 2

        # Structured X columns present alongside Y columns
        assert "工艺参数" in headers
        assert "配方·基体生胶" in headers
        assert "配方·补强填料" in headers
        assert "配方·硫化剂" in headers
        assert "工艺·硫化·温度" in headers
        assert "工艺·硫化·时间" in headers

        # Metric unit parens stripped & tear strength merged into ONE single column (no dual columns!)
        tear_cols = [h for h in headers if "撕裂强度" in h]
        assert tear_cols == ["撕裂强度"]
        assert "最大转矩 MH" in headers
        assert "正硫化时间 t90" in headers

        s1_row = next(r for r in mat_rows if r[headers.index("样品名称")] == "EPDM-CB50")
        s2_row = next(r for r in mat_rows if r[headers.index("样品名称")] == "EPDM-CB30")
        assert "Keltan 6950C" in s1_row[headers.index("配方·基体生胶")]
        assert "50 phr" in s1_row[headers.index("配方·补强填料")]
        assert "180 → 150 °C" in s1_row[headers.index("工艺·硫化·温度")]
        assert "1.25 t90 min" in s1_row[headers.index("工艺·硫化·时间")]
        # Equivalent unit unification: kN/m -> N/mm, N·m -> dN·m (2.45 * 10 = 24.5), kgf/cm² -> MPa (150 * 0.0980665 ≈ 14.71)
        assert "48.5 N/mm" in s1_row[headers.index("撕裂强度")]
        assert "34 N/mm" in s2_row[headers.index("撕裂强度")]
        assert "[图表估读]" in s2_row[headers.index("撕裂强度")]
        assert "24.5 dN·m" in s1_row[headers.index("最大转矩 MH")]
        assert "14.71 MPa" in s1_row[headers.index("拉伸强度")]
        # model_predicted explicitly tagged
        assert "[模型预测]" in s1_row[headers.index("正硫化时间 t90")]

        # Library projection haystack includes ingredients & process_params
        proj_ing = db.project_library_views(
            conn, domain_code="elastomer-compound", query="Keltan 6950C", view="measurements"
        )
        assert proj_ing["filtered_measurements"] == 5
        proj_pp = db.project_library_views(
            conn, domain_code="elastomer-compound", query="180 → 150", view="measurements"
        )
        assert proj_pp["filtered_measurements"] == 4

    # 2. Library HTML renders formula/process capsules + data_origin badges
    lib_html = client.get("/library?view=measurements&domain=elastomer-compound").get_data(
        as_text=True
    )
    assert "formula-chips" in lib_html
    assert "炭黑 N330" in lib_html
    assert "180 → 150" in lib_html
    assert "模型预测" in lib_html
    assert "图表估读" in lib_html

    # 3. Detail page reading view renders ingredients & process_params subtables
    mid = mat["material_id"]
    read_html = client.get(f"/sources/{mid}").get_data(as_text=True)
    assert "sub-table-readonly" in read_html
    assert "Keltan 6950C" in read_html
    assert "1.25 t90" in read_html
    assert "模型预测" in read_html

    # 4. Detail page direct edit updates samples (name/role/sample_type/route/family/composition/ingredients/process_params) & data_origin
    edit_html = client.get(f"/sources/{mid}?mode=edit").get_data(as_text=True)
    assert 'name="unit_0_sample_0_name"' in edit_html
    assert 'name="unit_0_sample_0_ing_0_name"' in edit_html
    assert 'name="unit_0_sample_0_pp_0_param"' in edit_html

    res_edit = client.post(
        f"/sources/{mid}/confirm",
        data={
            "_csrf": csrf_tok,
            "edit_mode": "structured",
            "title": "EPDM 配方 X+Y 建模验证论文（直编更新）",
            "abstract_zh": structured_draft["abstract_zh"],
            "unit_0_sample_0_name": "EPDM-CB55-Updated",
            "unit_0_sample_0_role": "核心实验组",
            "unit_0_sample_0_sample_type": "formulation",
            "unit_0_sample_0_process_route": "过氧化物硫化",
            "unit_0_sample_0_material_family": "EPDM/炭黑",
            "unit_0_sample_0_composition": "Keltan 6950C 100 phr; N330 55 phr; DCP 2.5 phr",
            "unit_0_sample_0_has_ing_editor": "1",
            "unit_0_sample_0_ing_0_role": "基体生胶",
            "unit_0_sample_0_ing_0_name": "EPDM",
            "unit_0_sample_0_ing_0_grade": "Keltan 6950C",
            "unit_0_sample_0_ing_0_amount_text": "100",
            "unit_0_sample_0_ing_0_unit": "phr",
            "unit_0_sample_0_ing_1_role": "补强填料",
            "unit_0_sample_0_ing_1_name": "炭黑 N330",
            "unit_0_sample_0_ing_1_grade": "N330",
            "unit_0_sample_0_ing_1_amount_text": "55",
            "unit_0_sample_0_ing_1_unit": "phr",
            "unit_0_sample_0_ing_1_is_variable": "1",
            "unit_0_sample_0_has_pp_editor": "1",
            "unit_0_sample_0_pp_0_stage": "后硫化",
            "unit_0_sample_0_pp_0_param": "温度",
            "unit_0_sample_0_pp_0_value_text": "150",
            "unit_0_sample_0_pp_0_unit": "°C",
            "meas_4_data_origin": "derived",
        },
        follow_redirects=False,
    )
    assert res_edit.status_code == 303

    with db.connect() as conn:
        updated = db.get_material(conn, mid)
        s0_new = updated["three_layer_draft"]["study_units"][0]["samples"][0]
        assert s0_new["name"] == "EPDM-CB55-Updated"
        assert s0_new["process_route"] == "过氧化物硫化"
        assert len(s0_new["ingredients"]) == 2
        assert s0_new["ingredients"][1]["amount_text"] == "55"
        assert s0_new["ingredients"][1]["is_variable"] is True
        assert s0_new["process_params"] == [
            {"stage": "后硫化", "param": "温度", "value_text": "150", "unit": "°C"}
        ]
        assert updated["three_layer_draft"]["measurements"][4]["data_origin"] == "derived"

    # Invalid sample edit is rejected by validate_three_layer (400)
    res_bad = client.post(
        f"/sources/{mid}/edit",
        data={
            "_csrf": csrf_tok,
            "edit_mode": "structured",
            "unit_0_sample_0_has_ing_editor": "1",
            "unit_0_sample_0_ing_0_role": "硫化剂",
            "unit_0_sample_0_ing_0_name": "",
            "unit_0_sample_0_ing_0_amount_text": "2",
            "unit_0_sample_0_ing_0_unit": "phr",
        },
    )
    assert res_bad.status_code == 400
    assert "校验未通过" in res_bad.get_data(as_text=True)

    # 5. Cross-domain column explosion guard: >=20 structured samples with many rare roles stay bounded
    with db.connect() as conn:
        many_samples = []
        for idx in range(22):
            many_samples.append(
                {
                    "sample_id": f"X-{idx}",
                    "name": f"Sample-{idx}",
                    "role": "实验组",
                    "composition": f"EPDM 100 + rare_{idx}",
                    "ingredients": [
                        {
                            "name": "EPDM",
                            "role": "基体生胶",
                            "grade": "",
                            "amount_text": "100",
                            "unit": "phr",
                            "is_variable": False,
                        },
                        {
                            "name": f"RareAdd-{idx}",
                            "role": f"稀有槽位_{idx}",
                            "grade": "",
                            "amount_text": "1",
                            "unit": "phr",
                            "is_variable": True,
                        },
                    ],
                }
            )
        bulk_draft = {
            "title": "批量配方列爆炸防护验证",
            "abstract_zh": "验证跨域全量导出时稀有 X 槽位受阈值与上限控制。",
            "study_units": [
                {
                    "unit_id": "u1",
                    "ordinal": 1,
                    "question": "列上限防护",
                    "design": "22 组样品",
                    "summary": "防列爆炸",
                    "limit_text": "",
                    "samples": many_samples,
                }
            ],
            "measurements": [],
            "findings": [],
            "locators": [
                {
                    "locator_id": "L1",
                    "page": 1,
                    "section": "S1",
                    "quote": "22 formulations",
                    "evidence_role": "supports",
                }
            ],
        }
        mat_bulk = db.create_material(
            conn,
            domain_code="elastomer-compound",
            material_type="paper",
            origin_kind="upload",
            title=bulk_draft["title"],
            source_uri="",
            file_name="bulk-x.md",
            file_sha256="sha-bulk-x-guard",
            file_bytes=b"# bulk",
            parsed_markdown="# bulk",
            created_by="researcher",
            status="confirmed",
        )
        conn.execute(
            """
            UPDATE materials
               SET three_layer_draft = %s, confirmed_by = 'researcher',
                   confirmed_at = clock_timestamp(), revision = revision + 1
             WHERE material_id = %s
            """,
            (json.dumps(bulk_draft), mat_bulk["material_id"]),
        )
        conn.commit()
        all_headers, _ = mb_export.build_library_wide_table(conn, domain_code="")
        ing_headers = [h for h in all_headers if h.startswith("配方·")]
        assert "配方·基体生胶" in ing_headers
        assert len(ing_headers) <= mb_export.MAX_INGREDIENT_X_COLS
        # Single-occurrence rare roles must be pruned in cross-domain >=20 structured export
        assert not any(h.startswith("配方·稀有槽位_") for h in ing_headers)


def test_worker_ignores_deleted_reference_domains_and_trigger_syncs_primary_update(temp_pg):
    from material_brain.worker import _execute_claimed_run

    with db.connect() as conn:
        db.create_domain(conn, "temp-ref-domain", "临时参考领域")
        mat = db.create_material(
            conn,
            domain_code="separator-coating",
            material_type="paper",
            origin_kind="upload",
            title="主域变更触发器测试文献",
            source_uri="",
            file_name="primary-update.pdf",
            file_sha256="sha-primary-update-trigger",
            file_bytes=b"%PDF-1.4\n%%EOF\n",
            parsed_markdown="## Page 1\n\ntest",
            created_by="researcher",
            status="confirmed",
            three_layer_draft=sample_three_layer("主域变更触发器测试文献"),
        )
        # Update primary domain directly in SQL; trigger must demote old primary and promote new primary.
        conn.execute(
            "UPDATE materials SET domain_code = %s WHERE material_id = %s",
            ("elastomer-compound", mat["material_id"]),
        )
        doms = db.list_material_domains(conn, mat["material_id"])
        by_code = {d["domain_code"]: d["is_primary"] for d in doms}
        assert by_code["elastomer-compound"] is True
        assert by_code["separator-coating"] is False

        # Create rd_task with valid + deleted reference domains
        task = db.create_rd_task(
            conn,
            domain_code="elastomer-compound",
            goal_input="验证已失效参考领域不阻断方案生成",
            created_by="researcher",
            reference_domains=["separator-coating", "temp-ref-domain"],
        )
        conn.execute("DELETE FROM domains WHERE domain_code = 'temp-ref-domain'")
        run_id = db.enqueue_run(conn, "rd_plan", task["task_id"], task["revision"], "researcher")
        conn.commit()
        run_row = conn.execute("SELECT * FROM agent_runs WHERE run_id = %s", (run_id,)).fetchone()

    def _fake_rd_runner(prompt, schema, setup_fn, settings, *, stage="", model_override=""):
        with tempfile.TemporaryDirectory() as tmp:
            setup_fn(Path(tmp))
            catalog = (Path(tmp) / "source" / "00_catalog.md").read_text(encoding="utf-8")
            assert "separator-coating" in catalog
            assert "temp-ref-domain" not in catalog
        return (
            {
                "generated_title": "容错失效参考领域方案",
                "hypothesis": "忽略已删除参考域后仍可正常生成方案。",
                "evidence_citations": [],
                "experimental_matrix": [
                    {
                        "sample_name": "E1",
                        "role": "实验组",
                        "formulation_or_process": "EPDM 100 phr + DCP 2 phr",
                        "expected_effect": "正常硫化",
                    }
                ],
                "test_protocol": "ASTM D412",
                "success_criteria": [
                    {
                        "metric": "拉伸强度",
                        "target": ">= 15",
                        "unit": "MPa",
                        "method": "ASTM D412",
                    }
                ],
                "risk_boundaries": "跨领域引用已降级过滤失效域。",
            },
            {
                "stage": stage,
                "agent": "openai_responses",
                "model": "gpt-6.3-astra",
                "usage": {"input_tokens": 100, "output_tokens": 50},
                "total_cost_usd": None,
                "duration_ms": 10,
            },
        )

    _execute_claimed_run(run_row, db.connect, runner=_fake_rd_runner)
    with db.connect() as conn:
        updated_task = db.get_rd_task(conn, task["task_id"])
        assert updated_task["plan_status"] == "waiting_human"
        assert updated_task["title"] == "容错失效参考领域方案"


def test_step_a_web_edit_roundtrip_and_wide_export(temp_pg):
    """Step A fields survive structured edit -> confirm -> legacy re-save -> library -> wide export."""
    app = web.create_app()
    client = app.test_client()
    login_html = client.get("/login").get_data(as_text=True)
    client.post(
        "/login",
        data={"_csrf": _csrf(login_html), "username": "researcher", "password": "pw-test"},
    )

    step_a_draft = {
        "schema_version": "1.0",
        "title": "Step A 隔膜多层测试文献",
        "abstract_zh": "研究 Al2O3 涂覆隔膜在不同测试体系下的厚度与电化学性能。",
        "test_systems": [
            {
                "system_id": "ts_1",
                "name": "NCM811/石墨全电池",
                "system_type": "full_cell",
                "cathode": "NCM811",
                "anode": "人造石墨",
                "electrolyte": "1M LiPF6 EC/DMC",
                "test_conditions": "1C, 25°C",
            }
        ],
        "study_units": [
            {
                "unit_id": "u1",
                "ordinal": 1,
                "question": "Al2O3 涂覆对复合隔膜厚度与倍率性能的影响",
                "design": "对比未涂覆 PE 基膜与 Al2O3 复合隔膜",
                "summary": "涂覆后复合隔膜厚度增加，全电池倍率性能提升。",
                "limit_text": "仅在 1C 倍率下测试",
                "confounders": "涂覆后孔隙率同步变化",
                "missing_params": ["涂布面密度", "浆料固含量"],
                "samples": [
                    {
                        "sample_id": "s_base",
                        "name": "PE-Base",
                        "role": "对照组",
                        "composition": "12 μm PE 微孔基膜",
                        "sample_type": "formulation",
                        "modification_tags": ["未改性基膜"],
                        "ingredients": [
                            {
                                "name": "PE 基膜",
                                "role": "基膜",
                                "grade": "E12",
                                "specs": "孔隙率 42%",
                                "amount_text": "12",
                                "unit": "μm",
                                "is_variable": False,
                            }
                        ],
                    },
                    {
                        "sample_id": "s_coat",
                        "name": "PE-Al2O3",
                        "role": "实验组",
                        "composition": "PE + 2 μm Al2O3 涂层",
                        "sample_type": "formulation",
                        "modification_tags": ["无机陶瓷涂覆"],
                        "ingredients": [
                            {
                                "name": "纳米 Al2O3",
                                "role": "功能填料",
                                "grade": "AKP-50",
                                "specs": "D50=200nm, BET=10m2/g",
                                "amount_text": "90",
                                "unit": "wt%",
                                "is_variable": True,
                            }
                        ],
                    },
                ],
            }
        ],
        "measurements": [
            {
                "measurement_id": "m1",
                "unit_id": "u1",
                "sample_id": "s_base",
                "metric": "厚度",
                "value_text": "12",
                "unit": "μm",
                "conditions": "25°C",
                "baseline_delta": "-",
                "data_origin": "table_measured",
                "measurement_object": "substrate",
                "measurement_basis": "基膜干态实测",
                "metric_direction": "neutral",
                "locator_ids": ["loc1"],
            },
            {
                "measurement_id": "m2",
                "unit_id": "u1",
                "sample_id": "s_coat",
                "metric": "厚度",
                "value_text": "14",
                "unit": "μm",
                "conditions": "25°C",
                "baseline_delta": "+2 μm",
                "data_origin": "table_measured",
                "measurement_object": "composite_separator",
                "measurement_basis": "复合隔膜总厚",
                "test_system_id": "ts_1",
                "metric_direction": "lower_is_better",
                "locator_ids": ["loc1"],
            },
        ],
        "findings": [
            {
                "finding_id": "f1",
                "unit_id": "u1",
                "relation_to_l1": "supports",
                "statement": "Al2O3 涂覆仅增加 2 μm 厚度即可显著改善耐热性。",
                "conditions": "1C, 25°C",
                "assessment": "supported",
                "assessment_rationale": "有 m1/m2 实测支撑",
                "evidence_basis": "experimental",
                "claim_type": "experimental_finding",
                "applicable_scope": "高镍三元全电池体系",
                "confounder_note": "未剥离孔隙率变化影响",
                "measurement_ids": ["m1", "m2"],
                "locator_ids": ["loc1"],
            }
        ],
        "locators": [
            {
                "locator_id": "loc1",
                "page": 1,
                "section": "3.1",
                "quote": "The coated separator thickness is 14 um.",
                "evidence_role": "supports",
            }
        ],
    }

    with db.connect() as conn:
        mat = db.create_material(
            conn,
            domain_code="separator-coating",
            material_type="paper",
            origin_kind="upload",
            title=step_a_draft["title"],
            source_uri="",
            file_name="step-a.pdf",
            file_sha256="sha-step-a-roundtrip",
            file_bytes=b"%PDF-1.4\n%%EOF\n",
            parsed_markdown="## Page 1\n\nThe coated separator thickness is 14 um.",
            created_by="researcher",
            status="waiting_human",
            three_layer_draft=step_a_draft,
        )
        mid = mat["material_id"]
        conn.commit()

    # 1. Structured edit & confirm saving Step A fields
    csrf = _csrf(client.get(f"/sources/{mid}").get_data(as_text=True))
    resp = client.post(
        f"/sources/{mid}/confirm",
        data={
            "_csrf": csrf,
            "edit_mode": "structured",
            "title": "Step A 隔膜多层测试文献（已修订）",
            "abstract_zh": step_a_draft["abstract_zh"],
            "has_ts_editor": "1",
            "ts_0_system_id": "ts_1",
            "ts_0_name": "NCM811/石墨全电池（修订）",
            "ts_0_system_type": "full_cell",
            "ts_0_cathode": "NCM811",
            "ts_0_anode": "人造石墨",
            "ts_0_electrolyte": "1M LiPF6 EC/DMC",
            "ts_0_test_conditions": "1C, 25°C",
            "unit_0_question": step_a_draft["study_units"][0]["question"],
            "unit_0_design": step_a_draft["study_units"][0]["design"],
            "unit_0_summary": step_a_draft["study_units"][0]["summary"],
            "unit_0_limit_text": step_a_draft["study_units"][0]["limit_text"],
            "unit_0_confounders": "涂覆后孔隙率与面密度同步变化",
            "unit_0_missing_params": "涂布面密度, 浆料固含量, 剥离强度",
            "unit_0_sample_0_name": "PE-Base",
            "unit_0_sample_0_role": "对照组",
            "unit_0_sample_0_composition": "12 μm PE 微孔基膜",
            "unit_0_sample_0_modification_tags": "未改性基膜, 基准对照",
            "unit_0_sample_0_has_ing_editor": "1",
            "unit_0_sample_0_ing_0_role": "基膜",
            "unit_0_sample_0_ing_0_name": "PE 基膜",
            "unit_0_sample_0_ing_0_grade": "E12",
            "unit_0_sample_0_ing_0_specs": "孔隙率 42%, 透气 180s",
            "unit_0_sample_0_ing_0_amount_text": "12",
            "unit_0_sample_0_ing_0_unit": "μm",
            "unit_0_sample_1_name": "PE-Al2O3",
            "unit_0_sample_1_role": "实验组",
            "unit_0_sample_1_composition": "PE + 2 μm Al2O3 涂层",
            "unit_0_sample_1_modification_tags": "无机陶瓷涂覆",
            "unit_0_sample_1_has_ing_editor": "1",
            "unit_0_sample_1_ing_0_role": "功能填料",
            "unit_0_sample_1_ing_0_name": "纳米 Al2O3",
            "unit_0_sample_1_ing_0_grade": "AKP-50",
            "unit_0_sample_1_ing_0_specs": "D50=200nm, BET=10m2/g",
            "unit_0_sample_1_ing_0_amount_text": "90",
            "unit_0_sample_1_ing_0_unit": "wt%",
            "unit_0_sample_1_ing_0_is_variable": "1",
            "meas_0_metric": "厚度",
            "meas_0_value_text": "12",
            "meas_0_unit": "μm",
            "meas_0_data_origin": "table_measured",
            "meas_0_measurement_object": "substrate",
            "meas_0_measurement_basis": "基膜干态实测",
            "meas_0_test_system_id": "",
            "meas_0_metric_direction": "neutral",
            "meas_0_conditions": "25°C",
            "meas_1_metric": "厚度",
            "meas_1_value_text": "14",
            "meas_1_unit": "μm",
            "meas_1_data_origin": "table_measured",
            "meas_1_baseline_delta": "+2 μm",
            "meas_1_measurement_object": "composite_separator",
            "meas_1_measurement_basis": "复合隔膜总厚",
            "meas_1_test_system_id": "ts_1",
            "meas_1_metric_direction": "lower_is_better",
            "meas_1_conditions": "25°C",
            "find_0_relation_to_l1": "supports",
            "find_0_claim_type": "design_guideline",
            "find_0_statement": step_a_draft["findings"][0]["statement"],
            "find_0_conditions": "1C, 25°C",
            "find_0_applicable_scope": "高镍三元全电池体系（更新）",
            "find_0_evidence_basis": "experimental",
            "find_0_assessment": "supported",
            "find_0_assessment_rationale": "有 m1/m2 实测支撑",
            "find_0_confounder_note": "未剥离孔隙率变化影响（更新）",
            "loc_0_page": "1",
            "loc_0_section": "3.1",
            "loc_0_quote": "The coated separator thickness is 14 um.",
        },
    )
    assert resp.status_code == 303

    # 2. Legacy form re-save omitting Step A fields must NOT silently drop them
    resp2 = client.post(
        f"/sources/{mid}/confirm",
        data={
            "_csrf": csrf,
            "edit_mode": "structured",
            "title": "Step A 隔膜多层测试文献（二次保存）",
            "abstract_zh": step_a_draft["abstract_zh"],
            "unit_0_question": step_a_draft["study_units"][0]["question"],
            "unit_0_design": step_a_draft["study_units"][0]["design"],
            "unit_0_summary": step_a_draft["study_units"][0]["summary"],
            "unit_0_limit_text": step_a_draft["study_units"][0]["limit_text"],
            "meas_0_metric": "厚度",
            "meas_0_value_text": "12",
            "meas_0_unit": "μm",
            "meas_1_metric": "厚度",
            "meas_1_value_text": "14",
            "meas_1_unit": "μm",
            "find_0_relation_to_l1": "supports",
            "find_0_statement": step_a_draft["findings"][0]["statement"],
            "find_0_assessment": "supported",
            "loc_0_page": "1",
            "loc_0_section": "3.1",
            "loc_0_quote": "The coated separator thickness is 14 um.",
        },
    )
    assert resp2.status_code == 303

    with db.connect() as conn:
        saved = db.get_material(conn, mid)
        d = saved["three_layer_draft"]
        assert d["test_systems"][0]["name"] == "NCM811/石墨全电池（修订）"
        assert d["study_units"][0]["confounders"] == "涂覆后孔隙率与面密度同步变化"
        assert d["study_units"][0]["missing_params"] == ["涂布面密度", "浆料固含量", "剥离强度"]
        assert d["study_units"][0]["samples"][0]["modification_tags"] == ["未改性基膜", "基准对照"]
        assert (
            d["study_units"][0]["samples"][0]["ingredients"][0]["specs"] == "孔隙率 42%, 透气 180s"
        )
        assert d["measurements"][0]["measurement_object"] == "substrate"
        assert d["measurements"][1]["measurement_object"] == "composite_separator"
        assert d["measurements"][1]["measurement_basis"] == "复合隔膜总厚"
        assert d["measurements"][1]["test_system_id"] == "ts_1"
        assert d["measurements"][1]["metric_direction"] == "lower_is_better"
        assert d["findings"][0]["claim_type"] == "design_guideline"
        assert d["findings"][0]["applicable_scope"] == "高镍三元全电池体系（更新）"
        assert d["findings"][0]["confounder_note"] == "未剥离孔隙率变化影响（更新）"

        # 3. Wide-table export splits metric by measurement_object
        from material_brain import export as mb_export

        headers, rows = mb_export.build_library_wide_table(
            conn, domain_code="separator-coating", query="Step A 隔膜多层测试文献"
        )
        assert any("复合隔膜" in h for h in headers)
        assert any("基膜/基底" in h for h in headers)
        assert len(rows) == 2

    # 4. Reading view & library views render Step A badges
    detail_html = client.get(f"/sources/{mid}").get_data(as_text=True)
    assert "NCM811/石墨全电池（修订）" in detail_html
    assert "涂覆后孔隙率与面密度同步变化" in detail_html
    assert "剥离强度" in detail_html
    assert "孔隙率 42%, 透气 180s" in detail_html
    assert "复合隔膜" in detail_html
    assert "复合隔膜总厚" in detail_html
    assert "设计准则/经验规律" in detail_html

    lib_meas_html = client.get("/library?view=measurements&q=PE-Al2O3").get_data(as_text=True)
    assert "复合隔膜" in lib_meas_html
    assert "复合隔膜总厚" in lib_meas_html

    lib_find_html = client.get("/library?view=findings").get_data(as_text=True)
    assert "设计准则/经验规律" in lib_find_html


def test_step_a_plus_web_edit_roundtrip_zero_loss(temp_pg):
    """Step A+ fields (properties, is_approx/uncertainty/replicates, observations, evidence_quality) survive Web edit roundtrip."""
    app = web.create_app()
    client = app.test_client()
    login_html = client.get("/login").get_data(as_text=True)
    client.post(
        "/login",
        data={"_csrf": _csrf(login_html), "username": "researcher", "password": "pw-test"},
    )

    step_a_plus_draft = {
        "schema_version": "1.0",
        "title": "Step A+ 全字段回环测试文献",
        "abstract_zh": "验证 Step A+ 全部新增结构化字段在 Web 编辑与确认入库后零丢失。",
        "test_systems": [
            {
                "system_id": "ts_plus_1",
                "name": "对称锂电池",
                "system_type": "symmetric_cell",
                "electrolyte": "1M LiTFSI DOL/DME",
                "test_conditions": "1 mA/cm2, 25°C",
            }
        ],
        "study_units": [
            {
                "unit_id": "u1",
                "ordinal": 1,
                "question": "SiO2 纳米粒子粒径对复合隔膜润湿性与电导率的影响",
                "design": "对比厂商规格基膜与 SiO2 涂覆隔膜",
                "summary": "SiO2 涂覆显著提升电解液润湿性。",
                "limit_text": "仅测试 25°C",
                "samples": [
                    {
                        "sample_id": "s_plus_1",
                        "name": "PE-SiO2-40",
                        "role": "实验组",
                        "composition": "PE + 40 nm SiO2",
                        "sample_type": "formulation",
                        "process_route": "水系涂覆",
                        "material_family": "PE/SiO2",
                        "modification_tags": ["亲水涂覆"],
                        "ingredients": [
                            {
                                "name": "气相 SiO2",
                                "role": "功能填料",
                                "grade": "Aerosil 200",
                                "specs": "亲水型气相二氧化硅",
                                "properties": [
                                    {
                                        "prop": "平均粒径",
                                        "value_text": "40",
                                        "unit": "nm",
                                        "value_num": 40.0,
                                    },
                                    {
                                        "prop": "密度",
                                        "value_text": "2.20",
                                        "unit": "g/cm³",
                                        "value_num": 2.2,
                                    },
                                ],
                                "amount_text": "8",
                                "unit": "wt%",
                                "is_variable": True,
                            }
                        ],
                        "process_params": [
                            {
                                "stage": "烘干",
                                "param": "温度",
                                "value_text": "75",
                                "unit": "°C",
                            }
                        ],
                    }
                ],
            }
        ],
        "measurements": [
            {
                "measurement_id": "M01",
                "unit_id": "u1",
                "sample_id": "s_plus_1",
                "metric": "离子电导率",
                "value_text": "1.85e-3",
                "value_num": 0.00185,
                "is_approx": True,
                "uncertainty": "0.12",
                "replicates": "n=3",
                "unit": "S/cm",
                "conditions": "25°C, 不锈钢对称池",
                "baseline_delta": "+45%",
                "data_origin": "text_reported",
                "measurement_object": "composite_separator",
                "test_system_id": "ts_plus_1",
                "metric_direction": "higher_is_better",
                "locator_ids": ["loc1"],
            },
            {
                "measurement_id": "M02",
                "unit_id": "u1",
                "sample_id": "s_plus_1",
                "metric": "基膜厚度",
                "value_text": "16",
                "value_num": 16.0,
                "unit": "μm",
                "conditions": "供应商规格书标称值",
                "baseline_delta": "-",
                "data_origin": "vendor_spec",
                "measurement_object": "substrate",
                "metric_direction": "target_range",
                "locator_ids": ["loc1"],
            },
        ],
        "observations": [
            {
                "observation_id": "OBS01",
                "unit_id": "u1",
                "sample_ids": ["s_plus_1"],
                "method": "FE-SEM",
                "observation_object": "coating_layer",
                "summary": "40 nm SiO2 颗粒均匀分散形成多孔互连网络，无明显团聚。",
                "conditions": "加速电压 5 kV，表面喷金",
                "test_system_id": "ts_plus_1",
                "locator_ids": ["loc1"],
            }
        ],
        "findings": [
            {
                "finding_id": "f1",
                "unit_id": "u1",
                "relation_to_l1": "supports",
                "statement": "均匀多孔的 SiO2 涂层改善电解液浸润并提升离子电导率。",
                "conditions": "25°C",
                "assessment": "supported",
                "assessment_rationale": "同时具备 M01 定量电导率与 OBS01 微观形貌支撑",
                "evidence_basis": "experimental",
                "claim_type": "experimental_finding",
                "evidence_quality": {
                    "evidence_type": "原位电化学 + FE-SEM 表征",
                    "control_adequacy": "含空白 PE 基膜对照",
                    "repeatability": "3 组平行样",
                    "variable_control": "单变量改变填料粒径",
                    "consistency": "形貌与电导率趋势一致",
                    "applicability": "液态醚类电解液体系",
                },
                "measurement_ids": ["M01", "M02"],
                "observation_ids": ["OBS01"],
                "locator_ids": ["loc1"],
            }
        ],
        "locators": [
            {
                "locator_id": "loc1",
                "page": 2,
                "section": "3.2",
                "quote": "Ionic conductivity reached ~1.85e-3 S/cm with uniform FE-SEM morphology.",
                "evidence_role": "supports",
            }
        ],
    }

    with db.connect() as conn:
        mat = db.create_material(
            conn,
            domain_code="separator-coating",
            material_type="paper",
            origin_kind="upload",
            title=step_a_plus_draft["title"],
            source_uri="",
            file_name="step-a-plus.pdf",
            file_sha256="sha-step-a-plus-roundtrip",
            file_bytes=b"%PDF-1.4\n%%EOF\n",
            parsed_markdown="## Page 2\n\nIonic conductivity reached ~1.85e-3 S/cm.",
            created_by="researcher",
            status="waiting_human",
            three_layer_draft=step_a_plus_draft,
        )
        mid = mat["material_id"]
        conn.commit()

    edit_page = client.get(f"/sources/{mid}").get_data(as_text=True)
    csrf_tok = _csrf(edit_page)

    # Confirm with structured form including Step A+ fields
    resp = client.post(
        f"/sources/{mid}/confirm",
        data={
            "_csrf": csrf_tok,
            "edit_mode": "structured",
            "title": "Step A+ 全字段回环测试文献（已确认）",
            "abstract_zh": step_a_plus_draft["abstract_zh"],
            "has_ts_editor": "1",
            "ts_0_system_id": "ts_plus_1",
            "ts_0_name": "对称锂电池",
            "ts_0_system_type": "symmetric_cell",
            "ts_0_electrolyte": "1M LiTFSI DOL/DME",
            "ts_0_test_conditions": "1 mA/cm2, 25°C",
            "unit_0_question": step_a_plus_draft["study_units"][0]["question"],
            "unit_0_design": step_a_plus_draft["study_units"][0]["design"],
            "unit_0_summary": step_a_plus_draft["study_units"][0]["summary"],
            "unit_0_limit_text": "仅测试 25°C",
            "unit_0_sample_0_name": "PE-SiO2-40",
            "unit_0_sample_0_role": "实验组",
            "unit_0_sample_0_composition": "PE + 40 nm SiO2",
            "unit_0_sample_0_sample_type": "formulation",
            "unit_0_sample_0_process_route": "水系涂覆",
            "unit_0_sample_0_material_family": "PE/SiO2",
            "unit_0_sample_0_modification_tags": "亲水涂覆",
            "unit_0_sample_0_has_ing_editor": "1",
            "unit_0_sample_0_ing_0_role": "功能填料",
            "unit_0_sample_0_ing_0_name": "气相 SiO2",
            "unit_0_sample_0_ing_0_grade": "Aerosil 200",
            "unit_0_sample_0_ing_0_specs": "亲水型气相二氧化硅",
            "unit_0_sample_0_ing_0_properties_json": json.dumps(
                step_a_plus_draft["study_units"][0]["samples"][0]["ingredients"][0]["properties"],
                ensure_ascii=False,
            ),
            "unit_0_sample_0_ing_0_amount_text": "8",
            "unit_0_sample_0_ing_0_unit": "wt%",
            "unit_0_sample_0_ing_0_is_variable": "1",
            "unit_0_sample_0_has_pp_editor": "1",
            "unit_0_sample_0_pp_0_stage": "烘干",
            "unit_0_sample_0_pp_0_param": "温度",
            "unit_0_sample_0_pp_0_value_text": "75",
            "unit_0_sample_0_pp_0_unit": "°C",
            "has_meas_approx_editor": "1",
            "meas_0_metric": "离子电导率",
            "meas_0_metric_direction": "higher_is_better",
            "meas_0_measurement_object": "composite_separator",
            "meas_0_value_text": "1.90e-3",
            "meas_0_is_approx": "1",
            "meas_0_uncertainty": "0.15",
            "meas_0_replicates": "n=4",
            "meas_0_unit": "S/cm",
            "meas_0_data_origin": "text_reported",
            "meas_0_baseline_delta": "+48%",
            "meas_0_test_system_id": "ts_plus_1",
            "meas_0_conditions": "25°C, 不锈钢对称池",
            "meas_1_metric": "基膜厚度",
            "meas_1_metric_direction": "target_range",
            "meas_1_measurement_object": "substrate",
            "meas_1_value_text": "16",
            "meas_1_unit": "μm",
            "meas_1_data_origin": "vendor_spec",
            "meas_1_baseline_delta": "-",
            "meas_1_conditions": "供应商规格书标称值",
            "obs_0_method": "FE-SEM",
            "obs_0_observation_object": "coating_layer",
            "obs_0_summary": "40 nm SiO2 颗粒均匀分散形成多孔互连网络（已核对）。",
            "obs_0_conditions": "加速电压 5 kV，表面喷金",
            "obs_0_test_system_id": "ts_plus_1",
            "find_0_relation_to_l1": "supports",
            "find_0_claim_type": "experimental_finding",
            "find_0_statement": step_a_plus_draft["findings"][0]["statement"],
            "find_0_conditions": "25°C",
            "find_0_evidence_basis": "experimental",
            "find_0_assessment": "supported",
            "find_0_eq_evidence_type": "原位电化学 + FE-SEM 表征",
            "find_0_eq_control_adequacy": "含空白 PE 基膜对照",
            "find_0_eq_repeatability": "4 组平行样",
            "find_0_eq_variable_control": "单变量改变填料粒径",
            "find_0_eq_consistency": "形貌与电导率趋势一致",
            "find_0_eq_applicability": "液态醚类电解液体系",
            "find_0_assessment_rationale": "同时具备 M01 定量电导率与 OBS01 微观形貌支撑",
            "find_0_observation_ids": "OBS01",
            "loc_0_page": "2",
            "loc_0_section": "3.2",
            "loc_0_quote": step_a_plus_draft["locators"][0]["quote"],
        },
    )
    assert resp.status_code == 303

    with db.connect() as conn:
        saved = db.get_material(conn, mid)
        d = saved["three_layer_draft"]
        ing0 = d["study_units"][0]["samples"][0]["ingredients"][0]
        assert len(ing0["properties"]) == 2
        assert ing0["properties"][0]["prop"] == "平均粒径"
        assert ing0["properties"][0]["value_num"] == 40.0
        assert ing0["properties"][1]["prop"] == "密度"
        assert ing0["properties"][1]["value_num"] == 2.2

        m0 = d["measurements"][0]
        assert m0["measurement_id"] == "M01"
        assert m0["is_approx"] is True
        assert m0["uncertainty"] == "0.15"
        assert m0["replicates"] == "n=4"
        assert abs(m0["value_num"] - 0.0019) < 1e-9
        assert m0["data_origin"] == "text_reported"
        assert d["measurements"][1]["data_origin"] == "vendor_spec"

        obs0 = d["observations"][0]
        assert obs0["observation_id"] == "OBS01"
        assert obs0["method"] == "FE-SEM"
        assert "已核对" in obs0["summary"]
        assert obs0["locator_ids"] == ["loc1"]

        f0 = d["findings"][0]
        assert f0["observation_ids"] == ["OBS01"]
        assert f0["evidence_quality"]["repeatability"] == "4 组平行样"
        assert len(f0["evidence_quality"]) == 6

    detail_html = client.get(f"/sources/{mid}").get_data(as_text=True)
    assert "平均粒径 40 nm" in detail_html
    assert "密度 2.20 g/cm³" in detail_html
    assert 'id="meas-row-M01"' in detail_html
    assert 'id="obs-row-OBS01"' in detail_html
    assert "badge-origin-text_reported" in detail_html
    assert "badge-origin-vendor_spec" in detail_html
    assert "4 组平行样" in detail_html
    assert 'data-jump-measurement="M01"' in detail_html
    assert 'data-jump-observation="OBS01"' in detail_html

    lib_html = client.get("/library?view=measurements&q=PE-SiO2-40").get_data(as_text=True)
    assert "正文报告" in lib_html
    assert "厂商/材料规格" in lib_html
    assert "n=4" in lib_html


def test_non_list_properties_json_rejected_without_clearing(temp_pg):
    """Non-list properties_json must raise ValueError (HTTP 400) and keep existing properties intact."""
    app = web.create_app()
    client = app.test_client()
    login_html = client.get("/login").get_data(as_text=True)
    client.post(
        "/login",
        data={"_csrf": _csrf(login_html), "username": "researcher", "password": "pw-test"},
    )

    draft = {
        "schema_version": "1.0",
        "title": "非数组 properties_json 校验测试文献",
        "abstract_zh": "验证非数组 JSON 提交报错且不清空已有 properties。",
        "study_units": [
            {
                "unit_id": "u1",
                "ordinal": 1,
                "question": "填料比表面积影响",
                "design": "单因素",
                "summary": "测试",
                "samples": [
                    {
                        "sample_id": "s1",
                        "name": "PE-SiO2-Guard",
                        "role": "实验组",
                        "composition": "PE + SiO2",
                        "ingredients": [
                            {
                                "name": "气相 SiO2",
                                "role": "功能填料",
                                "grade": "Aerosil 200",
                                "specs": "亲水型",
                                "properties": [
                                    {
                                        "prop": "密度",
                                        "value_text": "2.20",
                                        "unit": "g/cm³",
                                        "value_num": 2.2,
                                    }
                                ],
                                "amount_text": "8",
                                "unit": "wt%",
                                "is_variable": True,
                            }
                        ],
                    }
                ],
            }
        ],
        "measurements": [],
        "observations": [],
        "findings": [],
        "locators": [],
    }

    with db.connect() as conn:
        mat = db.create_material(
            conn,
            domain_code="separator-coating",
            material_type="paper",
            origin_kind="upload",
            title=draft["title"],
            source_uri="",
            file_name="guard-props.pdf",
            file_sha256="sha-guard-props-non-list",
            file_bytes=b"%PDF-1.4\n%%EOF\n",
            parsed_markdown="## Page 1\n\ntest",
            created_by="researcher",
            status="waiting_human",
            three_layer_draft=draft,
        )
        mid = mat["material_id"]
        conn.commit()

    edit_page = client.get(f"/sources/{mid}").get_data(as_text=True)
    resp = client.post(
        f"/sources/{mid}/confirm",
        data={
            "_csrf": _csrf(edit_page),
            "edit_mode": "structured",
            "title": draft["title"],
            "abstract_zh": draft["abstract_zh"],
            "unit_0_question": "填料比表面积影响",
            "unit_0_design": "单因素",
            "unit_0_summary": "测试",
            "unit_0_sample_0_name": "PE-SiO2-Guard",
            "unit_0_sample_0_role": "实验组",
            "unit_0_sample_0_composition": "PE + SiO2",
            "unit_0_sample_0_has_ing_editor": "1",
            "unit_0_sample_0_ing_0_role": "功能填料",
            "unit_0_sample_0_ing_0_name": "气相 SiO2",
            "unit_0_sample_0_ing_0_grade": "Aerosil 200",
            "unit_0_sample_0_ing_0_specs": "亲水型",
            "unit_0_sample_0_ing_0_properties_json": '{"prop": "密度", "value_text": "2.20"}',
            "unit_0_sample_0_ing_0_amount_text": "8",
            "unit_0_sample_0_ing_0_unit": "wt%",
        },
    )
    assert resp.status_code == 400
    assert "物性参数必须为 JSON 数组" in resp.get_data(as_text=True)

    with db.connect() as conn:
        saved = db.get_material(conn, mid)
        ing0 = saved["three_layer_draft"]["study_units"][0]["samples"][0]["ingredients"][0]
        assert len(ing0["properties"]) == 1
        assert ing0["properties"][0]["prop"] == "密度"


def test_library_search_indexes_properties_uncertainty_replicates_and_observation_count(temp_pg):
    """Library search indexes properties[], uncertainty, replicates; findings display observation_count."""
    app = web.create_app()
    client = app.test_client()
    login_html = client.get("/login").get_data(as_text=True)
    client.post(
        "/login",
        data={"_csrf": _csrf(login_html), "username": "researcher", "password": "pw-test"},
    )

    draft = {
        "schema_version": "1.0",
        "title": "科学库检索与表征观察计数测试文献",
        "abstract_zh": "验证 properties/uncertainty/replicates 检索与 observation_count 展示。",
        "study_units": [
            {
                "unit_id": "u1",
                "ordinal": 1,
                "question": "比表面积对电导率与形貌的影响",
                "design": "对比组",
                "summary": "高比表面积填料改善分散性。",
                "samples": [
                    {
                        "sample_id": "s1",
                        "name": "PE-Al2O3-BET210",
                        "role": "实验组",
                        "composition": "PE + Al2O3",
                        "ingredients": [
                            {
                                "name": "氧化铝微粉",
                                "role": "陶瓷填料",
                                "properties": [
                                    {
                                        "prop": "比表面积",
                                        "value_text": "210",
                                        "unit": "m²/g",
                                        "value_num": 210.0,
                                    }
                                ],
                                "amount_text": "12",
                                "unit": "wt%",
                            }
                        ],
                    }
                ],
            }
        ],
        "measurements": [
            {
                "measurement_id": "M01",
                "unit_id": "u1",
                "sample_id": "s1",
                "metric": "离子电导率",
                "value_text": "2.40e-3",
                "value_num": 0.0024,
                "unit": "S/cm",
                "uncertainty": "±0.5",
                "replicates": "n=5",
                "conditions": "25°C",
                "baseline_delta": "+35%",
                "data_origin": "text_reported",
                "locator_ids": ["loc1"],
            }
        ],
        "observations": [
            {
                "observation_id": "OBS01",
                "unit_id": "u1",
                "sample_ids": ["s1"],
                "method": "SEM",
                "observation_object": "coating_layer",
                "summary": "涂层均匀无裂纹。",
                "locator_ids": ["loc1"],
            },
            {
                "observation_id": "OBS02",
                "unit_id": "u1",
                "sample_ids": ["s1"],
                "method": "EDS",
                "observation_object": "coating_layer",
                "summary": "Al 元素分布均匀。",
                "locator_ids": ["loc1"],
            },
        ],
        "findings": [
            {
                "finding_id": "f_qual",
                "unit_id": "u1",
                "relation_to_l1": "supports",
                "statement": "纯定性表征结论：氧化铝在基膜表面形成均匀无裂纹涂覆层。",
                "conditions": "SEM + EDS",
                "assessment": "supported",
                "assessment_rationale": "由 OBS01 与 OBS02 支撑",
                "evidence_basis": "experimental",
                "measurement_ids": [],
                "observation_ids": ["OBS01", "OBS02"],
                "locator_ids": ["loc1"],
            },
            {
                "finding_id": "f_mixed",
                "unit_id": "u1",
                "relation_to_l1": "supports",
                "statement": "综合结论：高比表面积氧化铝提升离子电导率。",
                "conditions": "25°C",
                "assessment": "supported",
                "assessment_rationale": "由 M01 与 OBS01 共同支撑",
                "evidence_basis": "experimental",
                "measurement_ids": ["M01"],
                "observation_ids": ["OBS01"],
                "locator_ids": ["loc1"],
            },
        ],
        "locators": [
            {
                "locator_id": "loc1",
                "page": 3,
                "section": "3.1",
                "quote": "BET 210 m2/g, conductivity 2.40e-3 ±0.5 S/cm (n=5).",
                "evidence_role": "supports",
            }
        ],
    }

    with db.connect() as conn:
        db.create_material(
            conn,
            domain_code="separator-coating",
            material_type="paper",
            origin_kind="upload",
            title=draft["title"],
            source_uri="",
            file_name="lib-search-obs.pdf",
            file_sha256="sha-lib-search-obs",
            file_bytes=b"%PDF-1.4\n%%EOF\n",
            parsed_markdown="## Page 3\n\nBET 210 m2/g",
            created_by="researcher",
            status="confirmed",
            confirmed_by="researcher",
            three_layer_draft=draft,
        )
        conn.commit()

    for query in ("比表面积", "210", "±0.5", "n=5"):
        html = client.get(f"/library?view=measurements&q={query}").get_data(as_text=True)
        assert "PE-Al2O3-BET210" in html, f"Expected query {query!r} to match measurement row"
        assert "±0.5" in html
        assert "± ±0.5" not in html

    find_html = client.get("/library?view=findings&q=表征结论").get_data(as_text=True)
    assert "关联 2 条表征观察" in find_html
    assert "关联 0 条实测" not in find_html

    mixed_html = client.get("/library?view=findings&q=综合结论").get_data(as_text=True)
    assert "关联 1 条实测" in mixed_html
    assert "关联 1 条表征观察" in mixed_html


def test_default_effort_medium_migration_reset_and_settings_fold(temp_pg):
    # Fresh init_schema seeds effort == 'medium' and exposes default_effort
    with db.connect() as conn:
        profiles = db.load_agent_profiles(conn)
        assert len(profiles) == 8
        for key, prof in profiles.items():
            assert prof["effort"] == "medium", key
            assert prof["default_effort"] == "medium", key

        # Simulate legacy uncustomized empty effort + a user-customized effort='low'
        conn.execute(
            "UPDATE agent_profiles SET effort = '', is_customized = false WHERE agent_key = 'material_extract'"
        )
        conn.execute(
            "UPDATE agent_profiles SET effort = 'low', is_customized = true WHERE agent_key = 'material_audit'"
        )
        conn.commit()

        # Re-running idempotent init_schema upgrades uncustomized '' -> 'medium' without clobbering customized 'low'
        db.init_schema(conn)
        conn.commit()
        profiles2 = db.load_agent_profiles(conn)
        assert profiles2["material_extract"]["effort"] == "medium"
        assert profiles2["material_audit"]["effort"] == "low"

        # Resetting a customized profile restores effort to 'medium'
        db.reset_agent_profile(conn, "material_audit", actor="tester")
        conn.commit()
        profiles3 = db.load_agent_profiles(conn)
        assert profiles3["material_audit"]["effort"] == "medium"
        assert profiles3["material_audit"]["is_customized"] is False

    app = web.create_app()
    app.config["TESTING"] = True
    client = app.test_client()
    login_html = client.get("/login").get_data(as_text=True)
    client.post(
        "/login",
        data={"_csrf": _csrf(login_html), "username": "researcher", "password": "pw-test"},
    )
    resp = client.get("/settings?tab=agents&agent=material_extract")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    # Default effort='medium' must NOT force the advanced-override fold open
    assert '<details class="settings-fold" open>' not in html
