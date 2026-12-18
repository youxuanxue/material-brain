"""End-to-end behavior tests for MB (MaterialBrain) dual-loop workflows."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from material_brain import agent, db, seed, web, worker
from tests.test_schemas_and_sandbox import sample_three_layer


def _pg_bin(name: str) -> str | None:
    for prefix in ("/opt/homebrew/opt/postgresql@16/bin", "/usr/local/opt/postgresql@16/bin"):
        candidate = Path(prefix) / name
        if candidate.is_file():
            return str(candidate)
    return shutil.which(name)


@pytest.fixture()
def temp_pg(tmp_path: Path, monkeypatch):
    initdb = _pg_bin("initdb")
    pg_ctl = _pg_bin("pg_ctl")
    if not initdb or not pg_ctl:
        pytest.skip("PostgreSQL 16 binaries not installed")

    data_dir = tmp_path / "pgdata"
    with tempfile.TemporaryDirectory(prefix="mb-pg-", dir="/tmp") as sock_root:
        sock_dir = Path(sock_root)
        subprocess.run(
            [initdb, "-D", str(data_dir), "-A", "trust", "-U", "postgres"],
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
        monkeypatch.setenv("MB_API_KEY", "sk-env-dummy")
        try:
            with db.connect() as conn:
                db.init_schema(conn)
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
                {"material_id": "demo-rubber-exp", "item_id": "m1", "relevance": "参考对照"}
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

    # Settings encrypts API key and never echoes plaintext
    s_html = client.get("/settings").get_data(as_text=True)
    res = client.post(
        "/settings",
        data={
            "_csrf": _csrf(s_html),
            "version": "1",
            "provider_base_url": "https://api.tokenkey.dev",
            "api_key": "sk-secret-mb",
            "model": "gpt-6.3-astra",
            "timeout_seconds": "300",
            "max_budget_usd": "1.5",
        },
    )
    assert "sk-secret-mb" not in res.get_data(as_text=True)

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
        "rd_plan",
        "rd_feedback",
        "material_audit",
        "rd_feedback_audit",
        "material_closure_repair",
    ]
    ag_html = client.get("/settings?tab=agents&agent=material_extract").get_data(as_text=True)
    assert "素材三层抽取 Agent" in ag_html
    assert ag_html.index("研发领域字典") < ag_html.index("模型与运行时")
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
    assert "已保存并热生效" in res_ag.get_data(as_text=True)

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
    assert extract_call[1].startswith("HOT_RELOADED_PROMPT 领域：隔膜涂层 类型：paper")
    assert extract_call[2] == ["Read"]
    assert extract_call[3] == "gpt-6.3-astra-hot"

    # Reset back to factory default
    ag_html = client.get("/settings?tab=agents&agent=material_extract").get_data(as_text=True)
    res_reset = client.post(
        "/settings/agents/material_extract/reset",
        data={"_csrf": _csrf(ag_html)},
        follow_redirects=True,
    )
    assert "已恢复出厂默认配置" in res_reset.get_data(as_text=True)
