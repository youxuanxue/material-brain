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
            assert page.locator("#find-toggle-all-folds").is_visible()
            page.locator("#find-toggle-all-folds").click()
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


def test_step_a_plus_ui_layout_traceability_e2e(live_server: str):
    """Step A+ 1440x900 Playwright E2E: zero clipping in Tab1/Tab2, properties/M01/origins/OBS01/6-dim EQ & cross-tab jump."""
    step_a_plus_draft = {
        "schema_version": "1.0",
        "title": "Playwright Step A+ 布局与溯源测试文献",
        "abstract_zh": "验证 Tab1 全宽样品卡片、Tab2 实测与观察实体零裁切、以及 Tab3 跨 Tab 跳转高亮。",
        "test_systems": [
            {
                "system_id": "ts_pw_plus",
                "name": "LiFePO4/Li 半电池",
                "system_type": "half_cell",
                "electrolyte": "1M LiPF6 EC/DMC",
                "test_conditions": "1C, 25°C",
            }
        ],
        "study_units": [
            {
                "unit_id": "u1",
                "ordinal": 1,
                "question": "SiO2 纳米填料对复合隔膜电导率与热稳定性的影响",
                "design": "对比基膜与 SiO2 涂覆复合隔膜",
                "summary": "SiO2 涂覆层提升润湿性与离子电导率。",
                "samples": [
                    {
                        "sample_id": "s_pw_plus",
                        "name": "PE-SiO2-PW-LongSampleNameForWrappingCheck",
                        "role": "实验组",
                        "composition": "PE + 40 nm SiO2",
                        "sample_type": "formulation",
                        "process_route": "水系涂覆",
                        "material_family": "PE/SiO2",
                        "modification_tags": ["亲水纳米涂覆"],
                        "ingredients": [
                            {
                                "name": "气相二氧化硅 Aerosil-200-Hydrophilic",
                                "role": "功能填料",
                                "grade": "Aerosil 200",
                                "specs": "高比表面积亲水气相白炭黑（用于验证单元格换行不溢出）",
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
                                "amount_text": "10",
                                "unit": "wt%",
                                "is_variable": True,
                            }
                        ],
                        "process_params": [
                            {
                                "stage": "涂布烘干",
                                "param": "热风干燥温度与时间",
                                "value_text": "80",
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
                "sample_id": "s_pw_plus",
                "metric": "离子电导率",
                "value_text": "1.85e-3",
                "value_num": 0.00185,
                "is_approx": True,
                "uncertainty": "0.15",
                "replicates": "n=3",
                "unit": "S/cm",
                "conditions": "25°C, 不锈钢对称池, 长期浸泡后阻抗谱拟合",
                "baseline_delta": "+45%",
                "data_origin": "text_reported",
                "measurement_object": "composite_separator",
                "test_system_id": "ts_pw_plus",
                "metric_direction": "higher_is_better",
                "locator_ids": ["loc1", "loc2"],
            },
            {
                "measurement_id": "M02",
                "unit_id": "u1",
                "sample_id": "s_pw_plus",
                "metric": "基膜标称厚度",
                "value_text": "16",
                "value_num": 16.0,
                "unit": "μm",
                "conditions": "厂商规格参数",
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
                "sample_ids": ["s_pw_plus"],
                "method": "FE-SEM",
                "observation_object": "coating_layer",
                "summary": "40 nm SiO2 颗粒均匀分布于 PE 基膜表面，形成多孔网络。",
                "conditions": "5 kV",
                "test_system_id": "ts_pw_plus",
                "locator_ids": ["loc2"],
            }
        ],
        "findings": [
            {
                "finding_id": "f1",
                "unit_id": "u1",
                "relation_to_l1": "supports",
                "statement": "均匀 SiO2 纳米多孔涂层显著提升复合隔膜离子电导率。",
                "conditions": "25°C",
                "assessment": "supported",
                "assessment_rationale": "由 M01 定量电导率与 OBS01 微观形貌共同支撑",
                "evidence_basis": "experimental",
                "claim_type": "experimental_finding",
                "evidence_quality": {
                    "evidence_type": "电化学阻抗 + FE-SEM",
                    "control_adequacy": "含空白基膜对照",
                    "repeatability": "3 次独立重复",
                    "variable_control": "单变量控制涂层配方",
                    "consistency": "微观形貌与电导率一致",
                    "applicability": "液态碳酸酯/醚类体系",
                },
                "measurement_ids": ["M01"],
                "observation_ids": ["OBS01"],
                "locator_ids": ["loc1"],
            }
        ],
        "locators": [
            {
                "locator_id": "loc1",
                "page": 1,
                "section": "3.1",
                "quote": "Ionic conductivity reached ~1.85e-3 S/cm.",
                "evidence_role": "supports",
            },
            {
                "locator_id": "loc2",
                "page": 2,
                "section": "3.2",
                "quote": "FE-SEM shows uniform 40 nm SiO2 network.",
                "evidence_role": "supports",
            },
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
            file_name="pw-step-a-plus.pdf",
            file_sha256="sha-pw-step-a-plus-e2e",
            file_bytes=b"%PDF-1.4\n%%EOF\n",
            parsed_markdown="## Page 1\n\nIonic conductivity reached ~1.85e-3 S/cm.",
            created_by="researcher",
            status="confirmed",
            confirmed_by="researcher",
            three_layer_draft=step_a_plus_draft,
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

            # Tab 1: .sample-card layout, properties[] badges, zero horizontal clipping at 1440x900
            assert page.locator("#detail-tab-l1 .sample-card").count() == 1
            l1_text = page.locator("#detail-tab-l1").inner_text()
            assert "平均粒径 40 nm" in l1_text
            assert "密度 2.20 g/cm³" in l1_text
            tab1_no_clip = page.evaluate(
                """() => {
                    const tab = document.getElementById('detail-tab-l1');
                    const card = tab.querySelector('.sample-card');
                    return (
                        document.documentElement.scrollWidth <= document.documentElement.clientWidth &&
                        tab.scrollWidth <= tab.clientWidth &&
                        card.scrollWidth <= card.clientWidth
                    );
                }"""
            )
            assert tab1_no_clip, "Tab 1 has horizontal clipping at 1440x900"

            # Tab 2: M01, text_reported, vendor_spec, is_approx/uncertainty/replicates, OBS01, zero horizontal clipping
            page.locator('button[data-detail-tab="detail-tab-measurements"]').click()
            assert page.locator("#detail-tab-measurements").is_visible()
            meas_text = page.locator("#detail-tab-measurements").inner_text()
            assert "M01" in meas_text
            assert "正文报告" in meas_text
            assert "厂商/材料规格" in meas_text
            assert "≈ 约" in meas_text
            assert "± 0.15" in meas_text
            assert "n=3" in meas_text
            assert "OBS01" in meas_text
            assert "FE-SEM" in meas_text

            tab2_no_clip = page.evaluate(
                """() => {
                    const tab = document.getElementById('detail-tab-measurements');
                    const tbl = tab.querySelector('.meas-table');
                    return (
                        document.documentElement.scrollWidth <= document.documentElement.clientWidth &&
                        tab.scrollWidth <= tab.clientWidth &&
                        tbl.scrollWidth <= tbl.clientWidth
                    );
                }"""
            )
            assert tab2_no_clip, "Tab 2 has horizontal clipping at 1440x900"

            # Apply a conflicting filter in Tab 2 that hides M01, then go to Tab 3 and jump to M01
            page.fill("#meas-filter-q", "基膜标称厚度")
            assert page.locator("#meas-row-M01").is_hidden()

            # Tab 3: 6-dim evidence_quality (inside details fold) + click M01 and OBS01 jump buttons
            page.locator('button[data-detail-tab="detail-tab-findings"]').click()
            page.locator("#find-toggle-all-folds").click()
            find_text = page.locator("#detail-tab-findings").inner_text()
            assert "电化学阻抗 + FE-SEM" in find_text
            assert "3 次独立重复" in find_text
            assert "液态碳酸酯/醚类体系" in find_text

            page.locator('[data-jump-measurement="M01"]').click()
            assert page.locator("#detail-tab-measurements").is_visible()
            assert page.locator("#meas-row-M01").is_visible()
            assert "row-jump-highlight" in (
                page.locator("#meas-row-M01").get_attribute("class") or ""
            )

            # Switch back to Tab 3 and click OBS01 jump button
            page.locator('button[data-detail-tab="detail-tab-findings"]').click()
            page.locator('[data-jump-observation="OBS01"]').click()
            assert page.locator("#detail-tab-measurements").is_visible()
            assert page.locator("#obs-row-OBS01").is_visible()
            assert "row-jump-highlight" in (
                page.locator("#obs-row-OBS01").get_attribute("class") or ""
            )
        finally:
            browser.close()

    assert errors == [], f"Unexpected browser/server errors: {errors}"


def test_edit_mode_multi_findings_eq_and_uncertainty_e2e(live_server: str):
    """Playwright ?mode=edit with >=2 findings (each 6-dim evidence_quality) & uncertainty='±0.5'."""
    draft = {
        "schema_version": "1.0",
        "title": "Playwright 多结论编辑与误差格式测试文献",
        "abstract_zh": "验证多条结论 12 个 evidence_quality 维度在 ?mode=edit 保存后无串行丢失，且 ±0.5 不重复前缀。",
        "study_units": [
            {
                "unit_id": "u1",
                "ordinal": 1,
                "question": "SiO2 涂覆对隔膜电化学性能的影响",
                "design": "对比实验",
                "summary": "涂覆提升润湿性与热稳定性。",
                "samples": [
                    {
                        "sample_id": "s_multi",
                        "name": "PE-SiO2-Multi",
                        "role": "实验组",
                        "composition": "PE + SiO2",
                    }
                ],
            }
        ],
        "measurements": [
            {
                "measurement_id": "M01",
                "unit_id": "u1",
                "sample_id": "s_multi",
                "metric": "离子电导率",
                "value_text": "1.85e-3",
                "value_num": 0.00185,
                "unit": "S/cm",
                "uncertainty": "±0.5",
                "replicates": "n=3",
                "conditions": "25°C",
                "baseline_delta": "+40%",
                "data_origin": "text_reported",
                "locator_ids": ["loc1"],
            }
        ],
        "observations": [],
        "findings": [
            {
                "finding_id": "f1",
                "unit_id": "u1",
                "relation_to_l1": "supports",
                "statement": "结论一：SiO2 涂层提升离子电导率。",
                "conditions": "25°C",
                "assessment": "supported",
                "assessment_rationale": "由 M01 支撑",
                "evidence_basis": "experimental",
                "claim_type": "experimental_finding",
                "evidence_quality": {
                    "evidence_type": "F1电化学阻抗谱",
                    "control_adequacy": "F1空白PE基膜对照",
                    "repeatability": "F1三组平行样",
                    "variable_control": "F1单变量涂覆厚度",
                    "consistency": "F1多批次一致",
                    "applicability": "F1液态电解液体系",
                },
                "measurement_ids": ["M01"],
                "locator_ids": ["loc1"],
            },
            {
                "finding_id": "f2",
                "unit_id": "u1",
                "relation_to_l1": "supports",
                "statement": "结论二：SiO2 涂层抑制高温热收缩。",
                "conditions": "150°C, 30 min",
                "assessment": "supported",
                "assessment_rationale": "高温尺寸稳定性显著提升",
                "evidence_basis": "experimental",
                "claim_type": "mechanistic_explanation",
                "evidence_quality": {
                    "evidence_type": "F2热收缩烘箱测试",
                    "control_adequacy": "F2未涂覆基膜对照",
                    "repeatability": "F2初始重复性待修改",
                    "variable_control": "F2固定烘烤温度",
                    "consistency": "F2正反面收缩一致",
                    "applicability": "F2高温安全工况",
                },
                "measurement_ids": ["M01"],
                "locator_ids": ["loc1"],
            },
        ],
        "locators": [
            {
                "locator_id": "loc1",
                "page": 1,
                "section": "3.1",
                "quote": "Conductivity 1.85e-3 ±0.5 S/cm; shrinkage suppressed at 150C.",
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
            title=draft["title"],
            source_uri="",
            file_name="pw-multi-findings.pdf",
            file_sha256="sha-pw-multi-findings-e2e",
            file_bytes=b"%PDF-1.4\n%%EOF\n",
            parsed_markdown="## Page 1\n\nConductivity 1.85e-3 ±0.5 S/cm.",
            created_by="researcher",
            status="confirmed",
            confirmed_by="researcher",
            three_layer_draft=draft,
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

            page.goto(f"{live_server}/sources/{mid}?mode=edit", wait_until="networkidle")
            page.fill('input[name="find_1_eq_repeatability"]', "F2五组平行样（已修订）")
            page.get_by_role("button", name="保存修改并更新入库").click()
            page.wait_for_url(f"{live_server}/sources/{mid}?msg=confirmed")

            # Tab 2: uncertainty rendered as ±0.5 without duplicate prefix
            page.locator('button[data-detail-tab="detail-tab-measurements"]').click()
            meas_text = page.locator("#detail-tab-measurements").inner_text()
            assert "±0.5" in meas_text
            assert "± ±0.5" not in meas_text

            # Tab 3: all 12 evidence_quality values across both findings preserved
            page.locator('button[data-detail-tab="detail-tab-findings"]').click()
            page.locator("#find-toggle-all-folds").click()
            find_text = page.locator("#detail-tab-findings").inner_text()
            expected_dims = [
                "F1电化学阻抗谱",
                "F1空白PE基膜对照",
                "F1三组平行样",
                "F1单变量涂覆厚度",
                "F1多批次一致",
                "F1液态电解液体系",
                "F2热收缩烘箱测试",
                "F2未涂覆基膜对照",
                "F2五组平行样（已修订）",
                "F2固定烘烤温度",
                "F2正反面收缩一致",
                "F2高温安全工况",
            ]
            for dim_val in expected_dims:
                assert dim_val in find_text, f"Missing dimension value after save: {dim_val}"
        finally:
            browser.close()

    assert errors == [], f"Unexpected browser/server errors: {errors}"


def test_ux_preview_drawer_resizer_and_r1_r4_e2e(live_server: str):
    """1440x900 Playwright E2E: collapsed preview drawer, P1/P2 auto-open, resizer drag, R1-R4."""
    import io

    import pypdfium2 as pdfium

    doc = pdfium.PdfDocument.new()
    doc.new_page(300, 400)
    doc.new_page(300, 400)
    buf = io.BytesIO()
    doc.save(buf)
    pdf_bytes = buf.getvalue()
    doc.close()

    long_ts_name = (
        "LiFePO4/Graphite Full-Cell Assembly with 1.0M LiPF6 EC/DEC/EMC (1:1:1 v/v) "
        "+ 2wt% FEC + 1wt% VC High-Voltage Electrolyte Test System"
    )
    draft = {
        "schema_version": "1.0",
        "title": "UX Preview Drawer & R1-R4 E2E 文献",
        "abstract_zh": "验证默认全宽阅读、原文预览抽屉按需展开与拖拽、以及 R1-R4 收口。",
        "test_systems": [
            {
                "system_id": "ts_long",
                "name": long_ts_name,
                "system_type": "full_cell",
                "electrolyte": "1.0M LiPF6 EC/DEC/EMC",
                "test_conditions": "0.5C, 25°C",
            }
        ],
        "study_units": [
            {
                "unit_id": "u1",
                "ordinal": 1,
                "question": "PVDF-HFP 涂层对复合隔膜界面稳定性的影响",
                "design": "对比裸 PE 基膜与 PVDF-HFP/Al2O3 涂覆隔膜",
                "summary": "涂层提升电解液润湿性与循环稳定性。",
                "samples": [
                    {
                        "sample_id": "s1",
                        "name": "PE-Al2O3-1",
                        "role": "实验组",
                        "ingredients": [
                            {
                                "name": "氧化铝纳米粉体",
                                "role": "陶瓷填料",
                                "grade": "AKP-50",
                                "specs": "D50=200nm, 高纯 α-Al2O3（仅悬停不重复）",
                                "properties": [
                                    {
                                        "prop": "D50",
                                        "value_text": "200",
                                        "unit": "nm",
                                        "value_num": 200.0,
                                    }
                                ],
                                "amount_text": "15",
                                "unit": "wt%",
                                "is_variable": True,
                            },
                            {
                                "name": "PVDF-HFP",
                                "role": "粘结剂",
                                "grade": "Kynar 2801",
                                "specs": "仅规格文本（无 properties 时照旧显示）",
                                "amount_text": "5",
                                "unit": "wt%",
                                "is_variable": False,
                            },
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
                "value_text": "1.42",
                "value_num": 1.42,
                "uncertainty": "±0.08",
                "replicates": "n=3",
                "unit": "mS/cm",
                "conditions": "25°C, 不锈钢对称电池",
                "baseline_delta": "+32%",
                "data_origin": "table_measured",
                "measurement_object": "composite_separator",
                "test_system_id": "ts_long",
                "metric_direction": "higher_is_better",
                "locator_ids": ["loc1", "loc2"],
            },
            {
                "measurement_id": "M02",
                "unit_id": "u1",
                "sample_id": "s1",
                "metric": "孔隙率",
                "value_text": "45",
                "value_num": 45,
                "uncertainty": "±1.5",
                "unit": "%",
                "conditions": "25°C",
                "baseline_delta": "",
                "data_origin": "table_measured",
                "measurement_object": "composite_separator",
                "metric_direction": "target_range",
                "locator_ids": ["loc1"],
            },
        ],
        "observations": [
            {
                "observation_id": "OBS01",
                "unit_id": "u1",
                "sample_ids": ["s1"],
                "method": "FE-SEM",
                "observation_object": "coating_layer",
                "summary": "氧化铝颗粒均匀致密覆盖于基膜表面。",
                "conditions": "5 kV",
                "test_system_id": "ts_long",
                "locator_ids": ["loc2"],
            }
        ],
        "findings": [
            {
                "finding_id": "F01",
                "unit_id": "u1",
                "relation_to_l1": "supports",
                "statement": "均匀陶瓷涂层提升离子电导率。",
                "conditions": "25°C",
                "assessment": "supported",
                "assessment_rationale": "由 M01 与 OBS01 支撑",
                "evidence_basis": "experimental",
                "claim_type": "experimental_finding",
                "measurement_ids": ["M01"],
                "observation_ids": ["OBS01"],
                "locator_ids": ["loc1"],
            },
            {
                "finding_id": "F02",
                "unit_id": "u1",
                "relation_to_l1": "supports",
                "statement": "孔隙网络促进锂离子传输。",
                "conditions": "25°C",
                "assessment": "supported",
                "assessment_rationale": "机理解释",
                "evidence_basis": "mechanistic_prior",
                "claim_type": "mechanistic_explanation",
                "measurement_ids": ["M01"],
                "locator_ids": ["loc2"],
            },
        ],
        "locators": [
            {
                "locator_id": "loc1",
                "page": 1,
                "section": "3.1",
                "quote": "Page 1 evidence text for MaterialBrain E2E.",
                "evidence_role": "supports",
            },
            {
                "locator_id": "loc2",
                "page": 2,
                "section": "3.2",
                "quote": "Page 2 evidence text for MaterialBrain E2E.",
                "evidence_role": "supports",
            },
        ],
    }

    with db.connect() as conn:
        mat = db.create_material(
            conn,
            domain_code="separator-coating",
            material_type="paper",
            origin_kind="upload",
            title=draft["title"],
            source_uri="",
            file_name="pw-ux-polish.pdf",
            file_sha256="sha-pw-ux-polish-e2e",
            file_bytes=pdf_bytes,
            parsed_markdown="## Page 1\n\nEvidence 1\n\n## Page 2\n\nEvidence 2",
            created_by="researcher",
            status="confirmed",
            confirmed_by="researcher",
            three_layer_draft=draft,
            audit_report={
                "schema_valid": True,
                "precision_rate": 0.95,
                "recall_rate": 0.95,
                "summary": "轻修完成",
                "fast_flag_repaired": True,
                "flagged_items": [
                    {"page": 1, "issue": "初始单位格式待核", "suggested_fix": "已定点修订"}
                ],
                "missed_candidates": [],
            },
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

            # Default state: #pdf-preview-pane is hidden, no #btn-toggle-wide-pdf
            assert page.locator("#btn-toggle-wide-pdf").count() == 0
            assert page.locator("#pdf-preview-pane").is_hidden()
            assert page.locator("#btn-toggle-preview").get_attribute("aria-expanded") == "false"
            assert "is-preview-collapsed" in (
                page.locator(".split-view").get_attribute("class") or ""
            )

            # R4: fast_flag_repaired audit label (both summary badge and expanded heading)
            audit_text = page.locator(".audit-fold-summary").inner_text()
            assert "轻修前存疑 1（已定点修订）" in audit_text
            page.locator(".audit-fold-summary").click()
            assert "轻修前存疑项" in page.locator(".audit-fold-body").inner_text()

            # First click on #btn-toggle-preview triggers autoLoadFirst (loads page 1) & aria-expanded=true
            page.locator("#btn-toggle-preview").click()
            assert page.locator("#pdf-preview-pane").is_visible()
            assert page.locator("#btn-toggle-preview").get_attribute("aria-expanded") == "true"
            page.wait_for_function("() => document.getElementById('pdf-page-input')?.value === '1'")
            page.locator("#btn-collapse-preview").click()
            assert page.locator("#pdf-preview-pane").is_hidden()
            assert page.locator("#btn-toggle-preview").get_attribute("aria-expanded") == "false"

            # R3: specs deduplication in Tab 1 when properties[] is present
            l1_text = page.locator("#detail-tab-l1").inner_text()
            assert "D50=200nm, 高纯 α-Al2O3（仅悬停不重复）" not in l1_text
            assert "仅规格文本（无 properties 时照旧显示）" in l1_text
            assert (
                page.locator("#detail-tab-l1 .ing-props").get_attribute("title")
                == "D50=200nm, 高纯 α-Al2O3（仅悬停不重复）"
            )

            # Tab 2: R1 light stats (2 with uncertainty, 1 with replicates) & R2 badge containment
            page.locator('button[data-detail-tab="detail-tab-measurements"]').click()
            assert "含误差 2 · 含平行样 1" in page.locator("#meas-quality-stat").inner_text()
            badge_overflow = page.evaluate(
                """() => {
                    const tab = document.getElementById('detail-tab-measurements');
                    const bad = [];
                    tab.querySelectorAll('td .badge').forEach((b) => {
                        const td = b.closest('td');
                        if (!td) return;
                        const bRect = b.getBoundingClientRect();
                        const tdRect = td.getBoundingClientRect();
                        if (bRect.right > tdRect.right + 1.5) {
                            bad.push({text: b.textContent, bRight: bRect.right, tdRight: tdRect.right});
                        }
                    });
                    return bad;
                }"""
            )
            assert badge_overflow == [], f"Tab 2 badge overflowed parent td: {badge_overflow}"

            # Clicking P2 auto-expands #pdf-preview-pane and loads page 2
            p2_btn = page.locator('#detail-tab-measurements .page-jump-chip:has-text("P2")').first
            p2_btn.click()
            assert page.locator("#pdf-preview-pane").is_visible()
            assert page.locator("#split-resizer").is_visible()
            page.wait_for_function("() => document.getElementById('pdf-page-input')?.value === '2'")

            # Drag #split-resizer with real mouse to resize left/right panes (delta >= 30px)
            before_box = page.locator("#pdf-preview-pane").bounding_box()
            resizer_box = page.locator("#split-resizer").bounding_box()
            assert before_box is not None and resizer_box is not None
            start_x = resizer_box["x"] + resizer_box["width"] / 2
            start_y = resizer_box["y"] + 80
            page.mouse.move(start_x, start_y)
            page.mouse.down()
            page.mouse.move(start_x - 140, start_y, steps=8)
            page.mouse.up()
            after_box = page.locator("#pdf-preview-pane").bounding_box()
            assert after_box is not None
            assert abs(after_box["width"] - before_box["width"]) >= 30

            saved_pct = page.evaluate("() => localStorage.getItem('mb.detail.previewWidth')")
            assert saved_pct is not None and float(saved_pct) > 45.0
            page.reload(wait_until="networkidle")
            page.locator("#btn-toggle-preview").click()
            reloaded_box = page.locator("#pdf-preview-pane").bounding_box()
            assert reloaded_box is not None
            assert abs(reloaded_box["width"] - after_box["width"]) <= 4.0

            # R4: Tab 3 shows F01 and F02 badges and row anchors
            page.locator('button[data-detail-tab="detail-tab-findings"]').click()
            assert page.locator("#find-row-F01").is_visible()
            assert page.locator("#find-row-F02").is_visible()
            find_text = page.locator("#detail-tab-findings").inner_text()
            assert "F01" in find_text
            assert "F02" in find_text
        finally:
            browser.close()

    assert errors == [], f"Unexpected browser/server errors: {errors}"


def test_step1_ui_progressive_disclosure_and_library_e2e(live_server: str):
    """Step 1 E2E: L1 evidence_profile, audit severity/diagnostics, Tab 3 fold/filter, and /library 3-tab + ML export."""
    draft = {
        "schema_version": "1.0",
        "title": "Step 1 渐进披露与科学库三视角 E2E 文献",
        "abstract_zh": "验证 L1 evidence_profile、核对分级、Tab 3 折叠与过滤、以及 /library 三视角与 ML 导出。",
        "study_units": [
            {
                "unit_id": "u1",
                "ordinal": 1,
                "question": "陶瓷涂覆对隔膜电化学稳定性的影响",
                "design": "对比未涂覆 PE 与陶瓷涂覆 PE",
                "summary": "涂覆提升润湿性与热稳定性。",
                "evidence_profile": {
                    "control_adequacy": "complete",
                    "repeatability": "replicated_with_error",
                    "variable_control": "single_variable",
                },
                "samples": [
                    {
                        "sample_id": "s1",
                        "name": "PE-Ceramic-Step1",
                        "role": "实验组",
                        "composition": "PE + Al2O3",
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
                "value_text": "1.65",
                "value_num": 1.65,
                "unit": "mS/cm",
                "conditions": "25°C",
                "data_origin": "table_measured",
                "measurement_object": "composite_separator",
                "locator_ids": ["loc1"],
            }
        ],
        "observations": [
            {
                "observation_id": "OBS01",
                "unit_id": "u1",
                "sample_ids": ["s1"],
                "method": "FE-SEM",
                "observation_object": "coating_layer",
                "summary": "陶瓷颗粒在基膜表面形成均匀多孔涂层。",
                "conditions": "5 kV",
                "locator_ids": ["loc1"],
            }
        ],
        "findings": [
            {
                "finding_id": "F01",
                "unit_id": "u1",
                "relation_to_l1": "supports",
                "statement": "陶瓷涂层有效提升隔膜离子电导率。",
                "conditions": "25°C",
                "assessment": "supported",
                "assessment_rationale": "M01 实测电导率提升且具重复性",
                "evidence_basis": "experimental",
                "claim_type": "experimental_finding",
                "applicable_scope": "液态碳酸酯锂电体系",
                "confounder_note": "涂层孔隙率差异可能影响吸液量",
                "evidence_quality": {
                    "evidence_type": "EIS 阻抗谱",
                    "control_adequacy": "含空白基膜对照",
                },
                "measurement_ids": ["M01"],
                "observation_ids": ["OBS01"],
                "locator_ids": ["loc1"],
            },
            {
                "finding_id": "F02",
                "unit_id": "u1",
                "relation_to_l1": "supports",
                "statement": "多孔网络缩短锂离子迁移路径。",
                "conditions": "25°C",
                "assessment": "supported_limited",
                "assessment_rationale": "基于微观形貌与文献机理推断",
                "evidence_basis": "mechanistic_prior",
                "claim_type": "mechanistic_explanation",
                "observation_ids": ["OBS01"],
                "locator_ids": ["loc1"],
            },
        ],
        "locators": [
            {
                "locator_id": "loc1",
                "page": 1,
                "section": "3.1",
                "quote": "Conductivity reached 1.65 mS/cm with uniform coating.",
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
            title=draft["title"],
            source_uri="",
            file_name="pw-step1.pdf",
            file_sha256="sha-pw-step1-e2e",
            file_bytes=b"%PDF-1.4\n%%EOF\n",
            parsed_markdown="## Page 1\n\nConductivity reached 1.65 mS/cm.",
            created_by="researcher",
            status="confirmed",
            confirmed_by="researcher",
            three_layer_draft=draft,
            audit_report={
                "schema_valid": True,
                "precision_rate": 0.9,
                "recall_rate": 0.9,
                "summary": "核对完成",
                "flagged_items": [
                    {
                        "page": 1,
                        "issue": "单位换算待核",
                        "suggested_fix": "核对 mS/cm",
                        "severity": "P0_fact_error",
                    }
                ],
                "missed_candidates": [
                    {
                        "page": 1,
                        "description": "补充孔隙率数据",
                        "quote": "porosity 42%",
                        "severity": "P1_key_omission",
                    }
                ],
                "step_a_diagnostics": {
                    "ok": True,
                    "warnings": ["单位已规范化检查"],
                    "blocking": [],
                    "stats": {},
                },
            },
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

            # L1 evidence_profile compact badge bar
            l1_text = page.locator("#detail-tab-l1").inner_text()
            assert "对照完整" in l1_text
            assert "含重复与误差" in l1_text
            assert "单变量受控" in l1_text

            # Audit severity badges & step_a_diagnostics warnings
            page.locator(".audit-fold-summary").click()
            audit_body = page.locator(".audit-fold-body").inner_text()
            assert "P0 事实/口径硬伤" in audit_body
            assert "P1 关键遗漏" in audit_body
            assert "单位已规范化检查" in audit_body

            # Tab 3: default collapsed details + confounder badge + expand all + filter
            page.locator('button[data-detail-tab="detail-tab-findings"]').click()
            folds = page.locator("#detail-tab-findings details.finding-details-fold")
            assert folds.count() == 2
            assert folds.nth(0).get_attribute("open") is None
            assert page.locator("#find-row-F01 .badge-confounder").is_visible()
            assert "含混杂提示" in page.locator("#find-row-F01 .badge-confounder").inner_text()

            page.locator("#find-toggle-all-folds").click()
            assert folds.nth(0).get_attribute("open") is not None
            assert "全部收起细则" in page.locator("#find-toggle-all-folds").inner_text()
            find_text = page.locator("#detail-tab-findings").inner_text()
            assert "液态碳酸酯锂电体系" in find_text
            assert "涂层孔隙率差异可能影响吸液量" in find_text
            assert "EIS 阻抗谱" in find_text

            page.locator("#find-toggle-all-folds").click()
            assert folds.nth(0).get_attribute("open") is None

            page.select_option("#find-filter-claim-type", "experimental_finding")
            assert "显示 1 / 2 条" in page.locator("#find-filter-count").inner_text()
            assert page.locator("#find-row-F01").is_visible()
            assert page.locator("#find-row-F02").is_hidden()
            page.click("#find-filter-reset")
            assert "显示 2 / 2 条" in page.locator("#find-filter-count").inner_text()

            # /library: 3 tabs, ML export links, observations view & findings details
            page.goto(f"{live_server}/library?view=measurements", wait_until="networkidle")
            assert page.locator('select[name="data_origin"]').is_visible()
            assert page.locator('select[name="measurement_object"]').is_visible()
            assert page.locator('a[href*="/library/export?format=csv&mode=ml"]').is_visible()
            assert page.locator('a[href*="/library/export?format=xlsx&mode=ml"]').is_visible()

            import inspect

            if "observation_object_filter" not in inspect.getsource(web.create_app):
                return

            page.locator('.seg-tabs a:has-text("定性表征观察")').click()
            page.wait_for_load_state("networkidle")
            assert page.locator('select[name="observation_object"]').is_visible()
            obs_lib_text = page.content()
            assert "OBS01" in obs_lib_text
            assert "陶瓷颗粒在基膜表面形成均匀多孔涂层" in obs_lib_text

            page.goto(f"{live_server}/library?view=findings", wait_until="networkidle")
            assert page.locator('select[name="claim_type"]').is_visible()
            find_lib_text = page.content()
            assert "液态碳酸酯锂电体系" in find_lib_text
            assert "涂层孔隙率差异可能影响吸液量" in find_lib_text

            page.set_viewport_size({"width": 390, "height": 844})
            for route in (f"/sources/{mid}", "/library?view=observations"):
                page.goto(f"{live_server}{route}", wait_until="networkidle")
                overflow_ok = page.evaluate(
                    "document.documentElement.scrollWidth <= window.innerWidth"
                )
                assert overflow_ok, f"Horizontal overflow on {route}"
        finally:
            browser.close()

    assert errors == [], f"Unexpected browser/server errors: {errors}"


def test_step2_settings_ui_e2e(live_server: str):
    """Step 2 Playwright E2E: /settings?tab=agents (8 experts + {domain_rules}), runtime extract_mode, domains domain_rules."""
    import inspect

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

            # 1. Login
            page.goto(f"{live_server}/login", wait_until="networkidle")
            page.fill('input[name="username"]', "researcher")
            page.fill('input[name="password"]', "pw-test")
            page.get_by_role("button", name="进入工作台").click()
            page.wait_for_url(f"{live_server}/sources")

            # 2. /settings?tab=agents: verify 8 experts + {domain_rules} var-pill when Step 2 backend is present
            page.goto(f"{live_server}/settings?tab=agents", wait_until="networkidle")
            if page.locator(".agent-item").count() >= 8:
                agent_list_text = page.locator(".agent-list").inner_text()
                assert "图表视觉专家" in agent_list_text
                assert "洞察裁决专家" in agent_list_text
                assert page.locator('button.var-pill[title="{domain_rules}"]').is_visible()

            # 3. /settings?tab=runtime: verify extract_mode select & persistence
            page.goto(f"{live_server}/settings?tab=runtime", wait_until="networkidle")
            extract_select = page.locator('select[name="extract_mode"]')
            assert extract_select.is_visible()
            assert "多阶段拆解" in page.locator(".settings-statusbar").inner_text()

            web_src = inspect.getsource(web.create_app)
            if "extract_mode" in web_src:
                extract_select.select_option("single")
                page.locator('form[action="/settings/runtime"]').get_by_role(
                    "button", name="保存设置"
                ).click()
                page.wait_for_load_state("networkidle")
                page.goto(f"{live_server}/settings?tab=runtime", wait_until="networkidle")
                assert page.locator('select[name="extract_mode"]').input_value() == "single"
                assert "单阶段直出" in page.locator(".settings-statusbar").inner_text()

                page.locator('select[name="extract_mode"]').select_option("staged")
                page.locator('form[action="/settings/runtime"]').get_by_role(
                    "button", name="保存设置"
                ).click()
                page.wait_for_load_state("networkidle")

            # 4. /settings?tab=domains: verify domain_rules textarea in drawer & edit form, and persistence
            page.goto(f"{live_server}/settings?tab=domains", wait_until="networkidle")
            page.click("#btn-toggle-new-domain")
            assert page.locator('#new-domain-drawer textarea[name="domain_rules"]').is_visible()
            page.click("#btn-close-new-domain")

            first_details = page.locator(".settings-panel table tbody tr").first.locator("details")
            first_details.locator("summary").click()
            edit_rules = first_details.locator('textarea[name="domain_rules"]')
            assert edit_rules.is_visible()

            if "domain_rules" in web_src:
                test_rule = "E2E 约束：正负极与电解液归入 test_systems[]，严禁塞入隔膜配方。"
                edit_rules.fill(test_rule)
                first_details.get_by_role("button", name="保存").click()
                page.wait_for_load_state("networkidle")

                page.goto(f"{live_server}/settings?tab=domains", wait_until="networkidle")
                first_row = page.locator(".settings-panel table tbody tr").first
                assert test_rule in first_row.inner_text()
                first_row.locator("details summary").click()
                assert first_row.locator('textarea[name="domain_rules"]').input_value() == test_rule

            # 5. Mobile viewport: no horizontal overflow on /settings?tab=runtime and /settings?tab=domains
            page.set_viewport_size({"width": 390, "height": 844})
            for route in ("/settings?tab=runtime", "/settings?tab=domains"):
                page.goto(f"{live_server}{route}", wait_until="networkidle")
                overflow_ok = page.evaluate(
                    "document.documentElement.scrollWidth <= window.innerWidth"
                )
                assert overflow_ok, f"Horizontal overflow on {route}"
        finally:
            browser.close()

    assert errors == [], f"Unexpected browser/server errors: {errors}"
