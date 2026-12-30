"""Real Playwright Chromium E2E tests for MB (MaterialBrain) UI journeys."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright
from werkzeug.serving import make_server

from material_brain import db, web, worker
from tests.test_dual_loop_workflows import _fake_runner, temp_pg  # noqa: F401


def _find_chromium_executable(default_path: str) -> str | None:
    if default_path and Path(default_path).is_file():
        return default_path
    cache_root = Path.home() / "Library" / "Caches" / "ms-playwright"
    if cache_root.is_dir():
        candidates = sorted(
            cache_root.glob(
                "chromium-*/chrome-mac-*/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing"
            ),
            reverse=True,
        )
        if candidates:
            return str(candidates[0])
        shells = sorted(
            cache_root.glob(
                "chromium_headless_shell-*/chrome-headless-shell-*/chrome-headless-shell"
            ),
            reverse=True,
        )
        if shells:
            return str(shells[0])
    return None


@pytest.fixture()
def live_server(temp_pg):  # noqa: F811
    app = web.create_app()
    server = make_server("127.0.0.1", 0, app, threaded=True)
    port = server.server_port
    server_thread = threading.Thread(target=server.serve_forever, name="mb-e2e-http", daemon=True)
    server_thread.start()

    stop_worker = threading.Event()

    def _worker_loop() -> None:
        while not stop_worker.is_set():
            if not worker.process_next_run(runner=_fake_runner):
                stop_worker.wait(0.05)

    worker_thread = threading.Thread(target=_worker_loop, name="mb-e2e-worker", daemon=True)
    worker_thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        stop_worker.set()
        worker_thread.join(timeout=3)
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=3)


def test_full_dual_loop_browser_ui_e2e(live_server: str):
    errors: list[str] = []
    with sync_playwright() as p:
        exe = _find_chromium_executable(p.chromium.executable_path)
        launch_kwargs = {"headless": True}
        if exe:
            launch_kwargs["executable_path"] = exe
        browser = p.chromium.launch(**launch_kwargs)
        try:
            context = browser.new_context(viewport={"width": 1440, "height": 900})
            page = context.new_page()
            page.on("pageerror", lambda err: errors.append(f"pageerror: {err}"))
            page.on(
                "console",
                lambda msg: errors.append(f"console: {msg.text}") if msg.type == "error" else None,
            )
            page.on(
                "response",
                lambda res: (
                    errors.append(f"5xx: {res.status} {res.url}") if res.status >= 500 else None
                ),
            )

            # 1. Login via real UI
            page.goto(f"{live_server}/login", wait_until="networkidle")
            page.fill('input[name="username"]', "researcher")
            page.fill('input[name="password"]', "pw-test")
            page.get_by_role("button", name="进入工作台").click()
            page.wait_for_url(f"{live_server}/sources")

            # 2. Sources: drawer collapsed by default -> expand -> submit -> wait for HITL -> structured edit -> confirm
            drawer = page.locator("#new-source-drawer")
            assert drawer.is_hidden()
            page.click("#btn-toggle-new-source")
            assert drawer.is_visible()
            page.fill('input[name="title"]', "E2E 陶瓷涂覆隔膜试验")
            page.fill('textarea[name="raw_text"]', "140°C 热收缩率实测 5.0%")
            page.get_by_role("button", name="提交并开始智能解析").click()
            page.wait_for_selector("text=待人工核对", timeout=15000)

            assert page.locator('textarea[name="draft_json"]').count() == 0
            page.get_by_role("tab", name="✦ 让 Agent 按意见重抽").click()
            assert page.locator("#src-hitl-revise").is_visible()
            page.get_by_role("tab", name="✎ 直接修改内容").click()
            assert page.locator("#src-hitl-direct").is_visible()
            # Direct sample edit: update sample_1 (owner of meas_0) + add structured ingredient & process param + data_origin
            page.fill('input[name="unit_0_sample_1_name"]', "Al2O3-PE-E2E")
            page.click('button[data-add-ing="unit_0_sample_1_"]')
            page.fill('input[name="unit_0_sample_1_ing_0_role"]', "功能填料")
            page.fill('input[name="unit_0_sample_1_ing_0_name"]', "纳米 Al2O3")
            page.fill('input[name="unit_0_sample_1_ing_0_amount_text"]', "12")
            page.fill('input[name="unit_0_sample_1_ing_0_unit"]', "wt%")
            page.check('input[name="unit_0_sample_1_ing_0_is_variable"]')
            page.click('button[data-add-pp="unit_0_sample_1_"]')
            page.fill('input[name="unit_0_sample_1_pp_0_stage"]', "烘干")
            page.fill('input[name="unit_0_sample_1_pp_0_param"]', "温度")
            page.fill('input[name="unit_0_sample_1_pp_0_value_text"]', "80")
            page.fill('input[name="unit_0_sample_1_pp_0_unit"]', "°C")
            page.fill('textarea[name="meas_0_value_text"]', "4.6")
            page.select_option('select[name="meas_0_data_origin"]', "plot_estimated")
            page.locator("#src-hitl-direct-form").get_by_role(
                "button", name="确认入库（同步至科学库）"
            ).click()
            page.wait_for_selector("text=已确认入库", timeout=10000)
            assert "素材修改已保存并确认入库" in page.content()

            # Confirmed reading view: L1/L2-A/L2-B horizontal tabs + structured subtables + client-side measurement filter
            assert page.locator("#detail-tab-l1").is_visible()
            assert "纳米 Al2O3" in page.locator("#detail-tab-l1").inner_text()
            assert "80 °C" in page.locator("#detail-tab-l1").inner_text()
            assert page.locator("#detail-tab-measurements").is_hidden()
            assert page.locator("#detail-tab-findings").is_hidden()
            assert page.locator("#detail-tab-locators").count() == 0
            assert page.locator('textarea[name="meas_0_value_text"]').count() == 0
            page.locator('button[data-detail-tab="detail-tab-measurements"]').click()
            assert page.locator("#detail-tab-measurements").is_visible()
            assert "图表估读" in page.locator("#detail-tab-measurements").inner_text()
            page.fill("#meas-filter-q", "4.6")
            assert "显示 1 /" in page.locator("#meas-filter-count").inner_text()
            page.click("#meas-filter-reset")
            page.locator('button[data-detail-tab="detail-tab-findings"]').click()
            assert page.locator("#detail-tab-findings").is_visible()

            # 3. Library dual-view projection & structured ingredient search/capsules & data_origin badge
            page.goto(
                f"{live_server}/library?view=measurements&q=纳米+Al2O3", wait_until="networkidle"
            )
            assert page.locator('select[name="record_type"]').count() == 0
            lib_text = page.content()
            assert "4.6 %" in lib_text
            assert "纳米 Al2O3" in lib_text
            assert "图表估读" in lib_text
            assert "formula-chips" in lib_text
            page.goto(f"{live_server}/library?view=findings", wait_until="networkidle")
            assert "Al2O3 涂层显著抑制 PE 隔膜高温热收缩" in page.content()

            # 4. R&D Space loop: create MB-RD-0001 -> title edit -> structured plan edit -> lock -> feedback -> new material
            page.goto(f"{live_server}/tasks", wait_until="networkidle")
            page.fill('textarea[name="goal_input"]', "降低 150°C 隔膜热收缩率至 3% 以下")
            page.get_by_role("button", name="提交并生成实验方案").click()
            page.wait_for_selector("text=MB-RD-0002", timeout=15000)
            page.wait_for_selector("text=待人工核对", timeout=15000)

            page.fill('input[aria-label="编辑任务标题"]', "人工确认后的隔膜耐热优化任务")
            page.get_by_role("button", name="保存标题").click()
            page.wait_for_load_state("networkidle")
            assert "已手动修改" in page.content()

            assert page.locator('textarea[name="plan_json"]').count() == 0
            assert page.locator("#task-hitl-direct").is_visible()
            assert page.locator("#task-hitl-revise").is_hidden()
            page.get_by_role("tab", name="✦ 让 Agent 按意见重写").click()
            assert page.locator("#task-hitl-revise").is_visible()
            assert page.locator("#task-hitl-direct").is_hidden()
            page.get_by_role("tab", name="✎ 直接修改方案").click()
            assert page.locator("#task-hitl-direct").is_visible()

            page.fill('textarea[name="hypothesis"]', "Browser E2E 人工修正假设")
            page.locator('button[form="task-plan-direct-form"]').click()
            page.wait_for_selector("text=方案已锁定", timeout=10000)
            assert "Browser E2E 人工修正假设" in page.content()
            assert "实验方案已保存并锁定" in page.content()

            page.fill('textarea[name="notes"]', "Exp-5 实测 150°C 热收缩率 2.4%")
            page.get_by_role("button", name="提交实验结果并生成分析报告").click()
            page.wait_for_selector("text=实验结果分析与新素材沉淀", timeout=15000)
            assert "已达成目标" in page.content()
            assert "Exp-5 160°C 耐热涂覆实验记录" in page.content()

            # 5. Soft-delete material in browser -> undo/restore & search -> gone from /library -> restore from deleted filter
            page.goto(f"{live_server}/sources?q=新上传隔膜专利", wait_until="networkidle")
            assert page.locator("article.card").count() >= 1

            page.goto(f"{live_server}/sources", wait_until="networkidle")
            card = page.locator("article.card", has_text="新上传隔膜专利")
            card.get_by_role("button", name="删除").click()
            page.wait_for_selector("text=素材已删除", timeout=10000)
            assert page.locator("article.card", has_text="新上传隔膜专利").count() == 0

            page.goto(f"{live_server}/sources?status=deleted", wait_until="networkidle")
            del_card = page.locator("article.card", has_text="新上传隔膜专利")
            del_card.get_by_role("button", name="恢复素材").click()
            page.wait_for_selector("text=已确认入库", timeout=10000)

            # 6. Settings: verify masked API key preview, worker_concurrency & mobile 390px no horizontal overflow
            page.goto(f"{live_server}/settings?tab=runtime", wait_until="networkidle")
            assert "sk-d****mmy1" in page.content()
            assert page.input_value('input[name="worker_concurrency"]') == "3"
            assert page.input_value('input[name="max_attempts"]') == "3"
            assert page.input_value('input[name="auto_refine_rounds"]') == "2"
            page.fill('input[name="worker_concurrency"]', "4")
            page.get_by_role("button", name="保存设置").click()
            page.wait_for_selector("text=4 路并行", timeout=10000)

            page.goto(f"{live_server}/settings?tab=domains", wait_until="networkidle")
            domains_content = page.content()
            assert "领域划分三原则" in domains_content
            assert "同台竞技原则" in domains_content
            assert "产业组件锚定" in domains_content
            assert "正交双维" in domains_content
            assert "CPC H01M 50/40" in domains_content

            page.goto(f"{live_server}/settings?tab=costs", wait_until="networkidle")
            costs_content = page.content()
            assert "费用清单" in costs_content
            assert "导出审计 CSV" in costs_content

            page.set_viewport_size({"width": 390, "height": 844})
            for route in (
                "/settings?tab=agents",
                "/settings?tab=domains",
                "/settings?tab=runtime",
                "/settings?tab=costs",
                "/sources",
                "/library?view=measurements",
                "/library?view=findings",
                "/sources/demo-elastomer-exp",
                "/tasks/MB-RD-0002",
            ):
                page.goto(f"{live_server}{route}", wait_until="networkidle")
                overflow_ok = page.evaluate(
                    "document.documentElement.scrollWidth <= window.innerWidth"
                )
                assert overflow_ok, f"Horizontal overflow on {route}"
        finally:
            browser.close()

    assert errors == [], f"Unexpected browser/server errors: {errors}"


def test_step_a_source_detail_and_library_ui_e2e(live_server: str):
    step_a_draft = {
        "schema_version": "1.0",
        "title": "Playwright Step A 隔膜测试文献",
        "abstract_zh": "验证 Step A 测试体系、测量对象、优化方向与结论类型在真实浏览器中的展示与编辑。",
        "test_systems": [
            {
                "system_id": "ts_pw_1",
                "name": "LiFePO4/Li 半电池",
                "system_type": "half_cell",
                "cathode": "LiFePO4",
                "anode": "金属锂",
                "electrolyte": "1M LiPF6 EC/DEC",
                "test_conditions": "0.5C, 25°C",
            }
        ],
        "study_units": [
            {
                "unit_id": "u1",
                "ordinal": 1,
                "question": "陶瓷涂覆层对隔膜热收缩与倍率的影响",
                "design": "对比 PE 基膜与复合隔膜",
                "summary": "复合隔膜热收缩显著降低。",
                "limit_text": "仅测 140°C/1h",
                "confounders": "涂层厚度差异未完全匹配",
                "missing_params": ["面密度"],
                "samples": [
                    {
                        "sample_id": "s1",
                        "name": "PE-Ceramic-PW",
                        "role": "实验组",
                        "composition": "PE + Al2O3",
                        "sample_type": "formulation",
                        "modification_tags": ["陶瓷涂覆"],
                        "ingredients": [
                            {
                                "name": "纳米 Al2O3",
                                "role": "功能填料",
                                "grade": "AKP-50",
                                "specs": "D50=200nm",
                                "amount_text": "10",
                                "unit": "wt%",
                                "is_variable": True,
                            }
                        ],
                    }
                ],
            }
        ],
        "measurements": [
            {
                "measurement_id": "m1",
                "unit_id": "u1",
                "sample_id": "s1",
                "metric": "热收缩率",
                "value_text": "2.1",
                "unit": "%",
                "conditions": "140°C, 1h",
                "baseline_delta": "-18%",
                "data_origin": "table_measured",
                "measurement_object": "composite_separator",
                "measurement_basis": "MD 方向",
                "test_system_id": "ts_pw_1",
                "metric_direction": "lower_is_better",
                "locator_ids": ["loc1"],
            }
        ],
        "findings": [
            {
                "finding_id": "f1",
                "unit_id": "u1",
                "relation_to_l1": "supports",
                "statement": "陶瓷涂层有效抑制 PE 基膜热收缩。",
                "conditions": "140°C, 1h",
                "assessment": "supported",
                "assessment_rationale": "有 m1 实测支撑",
                "evidence_basis": "experimental",
                "claim_type": "experimental_finding",
                "applicable_scope": "动力电池高安全隔膜",
                "confounder_note": "涂层孔隙率可能影响吸液",
                "measurement_ids": ["m1"],
                "locator_ids": ["loc1"],
            }
        ],
        "locators": [
            {
                "locator_id": "loc1",
                "page": 1,
                "section": "3.2",
                "quote": "Shrinkage reduced to 2.1% at 140 C.",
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
            file_name="pw-step-a.pdf",
            file_sha256="sha-pw-step-a-e2e",
            file_bytes=b"%PDF-1.4\n%%EOF\n",
            parsed_markdown="## Page 1\n\nShrinkage reduced to 2.1% at 140 C.",
            created_by="researcher",
            status="waiting_human",
            three_layer_draft=step_a_draft,
        )
        mid = mat["material_id"]
        conn.commit()

    errors: list[str] = []
    with sync_playwright() as p:
        exe = _find_chromium_executable(p.chromium.executable_path)
        launch_kwargs = {"headless": True}
        if exe:
            launch_kwargs["executable_path"] = exe
        browser = p.chromium.launch(**launch_kwargs)
        try:
            context = browser.new_context(viewport={"width": 1440, "height": 900})
            page = context.new_page()
            page.on("pageerror", lambda err: errors.append(f"pageerror: {err}"))
            page.on(
                "console",
                lambda msg: errors.append(f"console: {msg.text}") if msg.type == "error" else None,
            )
            page.on(
                "response",
                lambda res: (
                    errors.append(f"5xx: {res.status} {res.url}") if res.status >= 500 else None
                ),
            )

            page.goto(f"{live_server}/login", wait_until="networkidle")
            page.fill('input[name="username"]', "researcher")
            page.fill('input[name="password"]', "pw-test")
            page.get_by_role("button", name="进入工作台").click()
            page.wait_for_url(f"{live_server}/sources")

            page.goto(f"{live_server}/sources/{mid}", wait_until="networkidle")
            assert page.locator('input[name="ts_0_name"]').is_visible()
            page.select_option('select[name="meas_0_measurement_object"]', "coating_layer")
            page.select_option('select[name="find_0_claim_type"]', "design_guideline")
            page.locator("#src-hitl-direct-form").get_by_role(
                "button", name="确认入库（同步至科学库）"
            ).click()
            page.wait_for_selector("text=已确认入库", timeout=10000)

            l1_text = page.locator("#detail-tab-l1").inner_text()
            assert "LiFePO4/Li 半电池" in l1_text
            assert "涂层厚度差异未完全匹配" in l1_text
            assert "D50=200nm" in l1_text
            assert "陶瓷涂覆" in l1_text

            page.locator('button[data-detail-tab="detail-tab-measurements"]').click()
            meas_text = page.locator("#detail-tab-measurements").inner_text()
            assert "涂层/改性层" in meas_text
            assert "↓" in meas_text
            assert "MD 方向" in meas_text
            assert "LiFePO4/Li 半电池" in meas_text

            page.locator('button[data-detail-tab="detail-tab-findings"]').click()
            find_text = page.locator("#detail-tab-findings").inner_text()
            assert "设计准则/经验规律" in find_text
            assert "m1" in find_text
            assert "动力电池高安全隔膜" in find_text
            assert "涂层孔隙率可能影响吸液" in find_text

            page.goto(
                f"{live_server}/library?view=measurements&q=PE-Ceramic-PW", wait_until="networkidle"
            )
            lib_m = page.content()
            assert "涂层/改性层" in lib_m
            assert "↓" in lib_m

            page.goto(f"{live_server}/library?view=findings", wait_until="networkidle")
            assert "设计准则/经验规律" in page.content()
        finally:
            browser.close()

    assert errors == [], f"Unexpected browser/server errors: {errors}"
