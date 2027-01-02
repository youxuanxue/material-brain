"""Sandboxed Claude CLI runner and hot-configurable dual-loop Agent pipelines for MaterialBrain."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import signal
import subprocess
import tempfile
import time
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from . import cli_runners
from .openai_runtime import (
    ALLOWED_PROTOCOLS as ALLOWED_PROTOCOLS,
)
from .openai_runtime import (
    DEFAULT_PROTOCOL,
    invoke_openai_sandbox_endpoint,
    normalize_protocol,
    resolve_endpoint_protocol,
)
from .openai_runtime import (
    PROTOCOL_LABELS as PROTOCOL_LABELS,
)
from .parser import build_readonly_sandbox, parse_source_bytes, render_pdf_page_images
from .schemas import (
    AUDIT_REPORT_SCHEMA,
    CHART_EXTRACT_PATCH_SCHEMA,
    FAST_REPAIR_PATCH_SCHEMA,
    INSIGHT_SYNTH_PATCH_SCHEMA,
    RD_FEEDBACK_EVAL_SCHEMA,
    RD_PLAN_SCHEMA,
    THREE_LAYER_SCHEMA,
    diagnose_step_a_quality,
    humanize_conditions,
    humanize_metric,
    humanize_role,
    infer_data_origin,
    infer_evidence_basis,
    merge_chart_patch,
    merge_fast_repair_patch,
    merge_insight_patch,
    sanitize_three_layer_metrics,
    validate_audit_report,
    validate_chart_patch,
    validate_fast_repair_patch,
    validate_insight_patch,
    validate_rd_feedback_eval,
    validate_rd_plan,
    validate_three_layer,
)

MAX_OUTPUT_BYTES = 4_000_000
MAX_INLINE_SANDBOX_BYTES = 500_000
DEFAULT_BASE_URL = "https://api.tokenkey.dev"
DEFAULT_MODEL = "gpt-6.3-astra"
DEFAULT_TIMEOUT_SECONDS = 600
DEFAULT_MAX_BUDGET_USD = 2.0
DEFAULT_WORKER_CONCURRENCY = 3
MIN_WORKER_CONCURRENCY = 1
MAX_WORKER_CONCURRENCY = 8
DEFAULT_MAX_ATTEMPTS = 3
MIN_MAX_ATTEMPTS = 1
MAX_MAX_ATTEMPTS = 8
DEFAULT_AUTO_REFINE_ROUNDS = 2
MIN_AUTO_REFINE_ROUNDS = 0
MAX_AUTO_REFINE_ROUNDS = 3

ALLOWED_SANDBOX_TOOLS = ("Read", "Grep", "Glob")
ALLOWED_EFFORTS = ("", "low", "medium", "high")
ALLOWED_EXTRACT_MODES = ("staged", "single")
DEFAULT_EXTRACT_MODE = "staged"
EXTRACT_MODE_LABELS = {
    "staged": "多阶段专职拆解（推荐）",
    "single": "单阶段直出",
}


class AgentExecutionError(RuntimeError):
    """Safe-to-display Agent CLI error without leaking credentials."""

    def __init__(self, code: str, message: str, *, failed_provenance: dict | None = None):
        self.code = code
        self.failed_provenance = failed_provenance
        super().__init__(f"{code}: {message}")


_USAGE_TOKEN_KEYS = (
    "input_tokens",
    "output_tokens",
    "thinking_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
)


def _extract_usage_and_cost(envelope: object) -> tuple[dict[str, int], float | None]:
    if not isinstance(envelope, dict):
        return {}, None
    raw_usage = envelope.get("usage") if isinstance(envelope.get("usage"), dict) else {}
    usage = {
        k: v
        for k, v in raw_usage.items()
        if k in _USAGE_TOKEN_KEYS and isinstance(v, int) and not isinstance(v, bool)
    }
    raw_cost = envelope.get("total_cost_usd")
    cost = (
        float(raw_cost)
        if isinstance(raw_cost, (int, float)) and not isinstance(raw_cost, bool)
        else None
    )
    return usage, cost


def validate_agent_tools(tools: list[str] | tuple[str, ...]) -> list[str]:
    """Validate that configured tools stay strictly within the read-only sandbox allowlist."""
    cleaned: list[str] = []
    for item in tools:
        name = str(item).strip()
        if not name:
            continue
        if name not in ALLOWED_SANDBOX_TOOLS:
            raise ValueError(f"只读沙箱仅允许 {ALLOWED_SANDBOX_TOOLS}，禁止启用 {name!r}")
        if name not in cleaned:
            cleaned.append(name)
    return cleaned


_THREE_LAYER_EXTRACT_CORE_RULES = (
    "请抽取正交三层架构信息并严格满足 JSON Schema（区分「文献/实验记录双轨」：带配方/实测的文献或实验记录须完整抽取 `test_systems[]`、`study_units[]`、`samples[]`、`measurements[]`、`findings[]`、`locators[]`；纯定性机理经验 `expert_note` 则按章节组织 `study_units` 与 `findings`，不伪造样品或实测）：\n"
    "1. `source_meta`：若为论文或专利，提取 `original_title`（原文标题）、`doi`、`year`（发表年份）、`venue`（期刊或专利局），无则填空串。\n"
    "2. `abstract_zh`：仅客观概括原文的研究对象、方法、核心实测结果与结论，**严禁**将外部关注重点中的未测目标温区或外部评价标准写入 `abstract_zh`。\n"
    "3. `test_systems[]`（独立测试体系）：为每套电化学或服役测试体系建立独立条目（含 `system_id`、`name`、`system_type` 如 `half_cell`/`full_cell`/`symmetric_cell`/`ionic_conductivity_cell`/`lsv_cv_cell`/`pouch_cell`/`other`、`cathode`、`anode`、`electrolyte`、`test_conditions`、`missing_info`），并在对应电化学 `measurements[]` 中绑定 `test_system_id`。\n"
    '4. L1 `study_units`：至少 1 个研究/技术单元，含 unit_id、ordinal、question、design、summary、limit_text、可选 `confounders`（混杂变量说明，如未受控工艺或测试载体差异）、`missing_params`（原文缺失的关键实验参数列表）、`evidence_profile`（单元级共性证据画像：`control_adequacy` 取 `complete`/`partial`/`none`、`repeatability` 取 `replicated_with_error`/`replicated_no_error`/`single_or_unreported`、`variable_control` 取 `single_variable`/`multi_variable_coupled`/`unclear`）、samples（sample_id、name、role、composition，以及可选的 `process_route`、`material_family`、`sample_type`、`modification_tags` 多标签如 `["表面改性"]`、`ingredients[]`、`process_params[]`——优先对齐 `{formulation_slots}`；role 用中文如 对照组/实验组/参比组）。\n'
    '   - **全对比样品建档与篇内 `sample_id` 归一化**：凡参与表格或曲线图对比的样品均须在对应单元 `samples` 中完整列出；**同一物理配方在全篇必须共享同一个 `sample_id`**，严禁因分属不同 `study_unit` 而拆成 `U1-S1`/`U2-S1` 导致 X→Y 断链；SEM/原位断口等表征复测直接复用原 `sample_id`，不得新造伪样品（仅确属原料/前驱体标 `sample_type="precursor"`，表征别名标 `"characterization_alias"`，默认配方样品标 `"formulation"`）；\n'
    '   - **结构化 `ingredients[]` 配方拆解**：将样品本体配方逐组分拆入 `ingredients[]`（每项含 `name`、`role`、`grade`、`specs`、`properties[]`、`amount_text`、`unit`、`is_variable`）：多组分须独立拆分，`specs` 保留原料物性摘要，**同时必须将原料数值物性拆入 `properties[]`**（每项含 `prop`、`value_text`、`unit`、`value_num`，如粒径 D50、BET 比表面积、分子量 Mw、孔径/克重/厚度，严禁只堆在 `specs` 字符串中），`role` 优先对齐 `{formulation_slots}` 中的常见槽位，`unit` 兼容 `phr`/`wt%`/`vol%`/`g`/`μm`/`质量比`，受控实验变量标 `is_variable: true`、固定底配方标 `false`；严格保留原文具体化学名、牌号与比例（严禁颠倒）。**测试载体/器件与外部测试环境信息归入 `test_systems[]`、`conditions` 或 `process_params(stage="测试组装")`，严禁混入样品本体 `ingredients[]`**；同时保留可读摘要写入 `composition`。\n'
    "   - **结构化 `process_params[]` 工艺拆解**：将制备、加工、热处理与测试组装等设定条件拆入 `process_params[]`（每项含 `stage`、`param`、`value_text`、`unit`），支持多段箭头（如 `180 → 150`）与符号时间（如 `1.25 t90`、`t90 → 300`）。\n"
    "5. L2 `measurements`：定量实测记录，绑定 unit_id、sample_id、metric、value_text、`value_num`、`is_approx`、`uncertainty`、`replicates`、unit、conditions、baseline_delta（同组对照差值，无则留空）、`data_origin`、`measurement_object`、`measurement_basis`、`test_system_id`（器件/电化学等体系指标必绑）、`metric_direction` 和至少 1 个 locator_id。\n"
    "   - **数值结构化、近似、误差与平行样数**：`value_text` 填纯数字（或区间文本），**严禁把 `约`/`~`/`≈` 混入纯数字中掩盖近似性**，若为约值/估读值须设 `is_approx: true`；可解析标量同步填 `value_num`（数值或 `null`）；原文给出标准差/误差棒（如 `±0.5`）填 `uncertainty`，给出平行样/重复次数（如 `n=3`）填 `replicates`。\n"
    "   - **指标命名与单位分离**：metric 优先对齐 `{standard_metrics}` 中的标准中文名称，**严禁在 `metric` 名称尾部夹带括号单位**（例如写 `'撕裂强度'` 而非 `'撕裂强度 (N/mm)'`，单位一律填 `unit` 字段）；测试工况、循环圈数等写入 `conditions` 而非写进 `metric`，conditions 使用自然中文表述，严禁输出英文 snake_case 或 `key=value` 串；\n"
    "   - **测量对象与口径标注**：必须填写 `measurement_object`（严格区分 `substrate` 基材、`coating_layer` 涂层、`composite_separator` 复合体、`raw_material` 原料、`slurry` 浆料、`interface` 界面、`separator_electrolyte` 体系界面、`cell` 测试器件、`bulk_compound` 本体、`other`）；必须填写 `measurement_basis`（明确测试方向、基准与保温时长等口径）；必须填写 `metric_direction`（`higher_is_better` / `lower_is_better` / `target_range` / `neutral`）；\n"
    "   - **数据来源隔离（`data_origin`，严格区分 6 类）**：明确标注 `data_origin` 为 `table_measured`（表格实测）、`text_reported`（正文直接报道实测）、`vendor_spec`（商用基材/原料厂商自带规格）、`plot_estimated`（图表读数估算）、`model_predicted`（模型拟合/理论预测值）或 `derived`（公式/差值推导计算），**严禁将商用规格标为 `table_measured`，严禁将模型预测值或推导值标为实测**；\n"
    "   - **配方/工艺与性能硬解耦**：`measurements` 仅保留可横向对比的物化/服役实测性能与关键几何尺寸（对齐 `{standard_metrics}`）；**严禁将加工工艺设定参数（如温度/时间/压力）或纯配方配比塞入 `measurements`**，这些信息必须归入 `samples[].process_params[]` / `samples[].ingredients[]` 或 `conditions`；\n"
    "   - **按需精准读图（严禁逐页全读 PNG）**：若 `source/metadata.json` 的 `page_images` 存在图像，先通过 `source/fulltext.md` 定位含有关键性能对比曲线（如循环寿命终点、高倍率相对容量、多温度点热收缩）且正文与表格未给出全部样品逐点数值的具体页码，**仅对那 1–3 个关键图表页调用 `Read` 查看对应的 `source/page_images/page-001.png`（完整清单见 `source/metadata.json`）**，严禁把封面、纯文字页或参考文献页的 PNG 全部打开；从坐标轴读取清晰可辨的各对比样品关键终点/代表点数值写入 `measurements`，并在 `conditions` 中明确注明 `（图表读数估算，约值）`，`locator_ids` 指向该图所在页；仅当图像坐标轴过于模糊无法分辨曲线归属时才跳过并在 `limit_text` 说明。\n"
    "6. L2 `observations[]`（独立定性表征观察实体）：将 SEM、FE-SEM、TEM、AFM、XRD、FTIR、XPS、接触角形貌照片、截面形貌等定性表征观察独立抽取到顶层 `observations[]`（含 `observation_id`、`unit_id`、`sample_ids`、`method`、`observation_object`、`summary`、`conditions`、`test_system_id`、`locator_ids`），严禁为表征复测新造伪样品，也不要把纯定性形貌描述硬塞进 `measurements[]`；不同测量对象（如无涂层裸基膜 `substrate` 与涂覆样品 `coating_layer`）的形貌观察须拆分为独立 `observations[]` 条目，严禁将裸基膜塞入 `coating_layer` 观察的 `sample_ids`。\n"
    "7. L2 `findings`：科学结论与判断（含关键机理解释如疏水性、曲折度、微观形貌），绑定 unit_id、relation_to_l1、statement、conditions、`claim_type`（`experimental_finding` 实验实测结论 / `mechanistic_explanation` 机理解释 / `author_speculation` 作者推测 / `design_guideline` 设计准则）、`evidence_basis`（`experimental` 实测支撑 / `mechanistic_prior` 机理经验先验 / `literature_review` 文献综述归纳）、`measurement_ids`、`observation_ids`（绑定相关 `observations[]`）、真实 `assessment`、`assessment_rationale`、6 维结构化 `evidence_quality`（`evidence_type`, `control_adequacy`, `repeatability`, `variable_control`, `consistency`, `applicability`）、`applicable_scope`（适用条件边界）、`confounder_note`（混杂因素备注）和至少 1 个 locator_id。\n"
    "   - **L2-B 结论降噪指令（必须严格遵守）**：① 将该研究单元共性的对照充分性、重复性与变量控制写入 `study_units[].evidence_profile`；② 每研究单元精选 **3–8 条**高价值科学洞察写入 `findings[]`，**禁止纯数字复述**（纯实测数值已由 `measurements[]` 承载，`findings` 只写规律、机制、边界与权衡）；③ `findings[].confounder_note` 与 `evidence_quality` **仅填本条结论独有差异**（与单元 `evidence_profile` 相同的共性无需每条重复，无独有差异则留空）；\n"
    '   - **硬性一致性约束**：① `evidence_basis=="experimental"` 须绑定全部相关 `measurement_ids` 或 `observation_ids`（纯定性表征实验结论允许仅绑定 `observation_ids`，严禁同时留空）；② **`claim_type == "author_speculation"` 严禁评为 `supported` 或 `supported_limited`**，必须评为 `insufficient_evidence`（若与实测矛盾则评 `refuted` 或 `mixed_evidence`）；③ 依据对照完整性、重复性/误差棒与混杂变量给出真实客观的 `assessment` 与 `assessment_rationale`。\n'
    "8. L3 `locators`：原文锚点（locator_id、正整数 page、section、原文 quote、evidence_role），数值引文应指向数值或图表所在页。\n"
    "严禁产生孤立 L2 记录或悬空 locator_id，严禁推断原文未说明的测试条件（如未说明室温则不得擅自添加）。"
)

_THREE_LAYER_AUDIT_CORE_RULES = (
    '1. 评估 precision_rate（0~1）：核查测量数值、单位、条件、样品配方比例（含 `ingredients[]` 组分角色/用量有无颠倒、`specs` 及原料数值物性 `ingredients[].properties[]` 是否丢失或未拆分、是否误将测试载体/器件信息塞入样品本体 `ingredients[]`）、`process_params[]` 是否误将加工工艺设定参数写入 `measurements[]`、同一物理配方是否跨单元分裂为不同 `sample_id` 或新造 SEM 伪样品、`metric` 是否夹带括号单位、`measurements[]` 的 `value_num`/`is_approx`/`uncertainty`/`replicates` 是否准确、`measurement_object`（是否混淆不同测量对象）、`measurement_basis`（是否缺失测试方向/基准/保温时长等口径）、`test_system_id`（体系实测是否绑定独立 `test_systems[]`）、`metric_direction`、`data_origin`（是否严格区分 `table_measured`/`text_reported`/`vendor_spec`/`plot_estimated`/`model_predicted`/`derived`，是否将商用原料规格/模型预测/差值推导误标为 `table_measured`）、`observations[]` 与 `findings[].observation_ids` 绑定是否准确（**检查是否将不同测量对象如未改性基材与改性涂层混入同一 `observations[].sample_ids`**）、`findings[]`（`evidence_basis=="experimental"` 是否绑定了相关 `measurement_ids` 或 `observation_ids`、**是否将 `claim_type=="author_speculation"` 误评为 `supported` 或 `supported_limited`——一旦发现必须列入 `flagged_items` 要求降级为 `insufficient_evidence`**、是否遵守单元 `evidence_profile`、`findings[].evidence_quality` 独有差异填写与 3–8 条高价值洞察降噪规范）与判断忠实于原文的比例；检查 `abstract_zh` 是否混入了原文未提及的外部评价或未测温区（若有则写入 `flagged_items`）。对于 `conditions` 中明确标注 `（图表读数估算` 或 `data_origin="plot_estimated"` 的测量项，仅按需查看对应关键图表页的 `source/page_images/page-001.png` 核验其量级和曲线趋势是否合理吻合——**允许合理的目测读数误差，严禁仅因正文未印刷具体数字而误判为不忠实**。\n'
    "2. 评估 recall_rate（0~1）：对照 `{standard_metrics}`、`{formulation_slots}` 与已定位的关键图表页（完整清单见 `source/metadata.json` 的 `page_images` 字段），检查是否遗漏了对比图中的样品清单、独立 `test_systems[]` 配置、具体电极/基材牌号、配方要素（`ingredients[]`/`properties[]`/`specs`/`composition`）、`study_units[].confounders`/`missing_params`/`evidence_profile`、工艺条件（`process_params[]`）、**关键 SEM/FE-SEM/XRD/FTIR 等定性表征 `observations[]`** 或关键机理解释；**漏抽关键 SEM 等定性表征或核心对比曲线图（如循环对比终点、高倍率相对容量点、力学性能曲线）在正文无表格但图像坐标清晰可读时，若草稿未抽取对应表征观察或图表估算值，须列入 `missed_candidates` 要求补抽**。\n"
    "3. **`severity` 分级规范（`flagged_items[]` 与 `missed_candidates[]` 每项必填 `severity`）**：\n"
    "   - `P0_fact_error`（P0 事实/口径硬伤）：数值/单位/样品/配方颠倒、量纲矛盾（如离子电导率用纯电导单位）、裸基膜混入涂层观察、`author_speculation` 误评为 `supported`/`supported_limited`、`experimental` 结论无实测/观察绑定、虚构数据或外部评价混入 `abstract_zh`；\n"
    "   - `P1_key_omission`（P1 关键遗漏）：漏抽核心对比样品、关键性能曲线/表格实测数据、关键 SEM/XRD 等定性表征 `observations[]`、独立 `test_systems[]`、关键 `measurement_basis`/`measurement_object`；\n"
    "   - `P2_minor`（P2 细节完善）：非关键表述润色、次要补充说明或轻微格式完善。\n"
    "4. 用中文给出简明 summary。"
)


DEFAULT_AGENT_PROFILES: dict[str, dict] = {
    "material_extract": {
        "name": "素材解析专家",
        "group": "核心专家（常用）",
        "short_desc": "提取研究问题、实测数据与结论",
        "description": "阅读论文、专利或实验记录，提取研究问题、样品设计、实测数据、结论及原文出处。",
        "variables": (
            "{domain_name}",
            "{domain_description}",
            "{focus_hints}",
            "{standard_metrics}",
            "{formulation_slots}",
            "{material_type}",
            "{domain_rules}",
        ),
        "schema_name": "THREE_LAYER_SCHEMA",
        "schema_label": "素材结构化数据格式",
        "schema_preview": json.dumps(THREE_LAYER_SCHEMA, ensure_ascii=False, indent=2),
        "default_tools": ["Read", "Grep", "Glob"],
        "default_effort": "",
        "default_system_prompt": "",
        "default_prompt_template": (
            "你是 MaterialBrain（MB）材料科学知识抽取专家。请先读取 `source/metadata.json` 与 `source/fulltext.md`（`source/fulltext.md` 已包含按 `## Page N` 组织的完整全文，**无需再逐个读取 `source/pages/page-*.md`**，仅在按页定位局部核对时按需读单页）。\n"
            "目标领域：{domain_name}（{domain_description}）；检索关注重点：{focus_hints}。\n"
            "领域推荐标准指标与单位：{standard_metrics}\n"
            "领域样品配方与体系要素：{formulation_slots}\n"
            "领域专属约束：{domain_rules}\n"
            "素材类型：{material_type}。\n" + _THREE_LAYER_EXTRACT_CORE_RULES
        ),
    },
    "material_chart_extract": {
        "name": "图表视觉专家",
        "group": "核心专家（常用）",
        "short_desc": "按需精读图表页补充曲线数据与形貌表征",
        "description": "在多阶段抽取中对照 base_draft.json 精读关键图表页 PNG，补抽曲线定量读数与 SEM/TEM/XRD 等定性表征观察。",
        "variables": (
            "{domain_name}",
            "{standard_metrics}",
            "{formulation_slots}",
            "{domain_rules}",
        ),
        "schema_name": "CHART_EXTRACT_PATCH_SCHEMA",
        "schema_label": "图表视觉补丁格式",
        "schema_preview": json.dumps(CHART_EXTRACT_PATCH_SCHEMA, ensure_ascii=False, indent=2),
        "default_tools": ["Read", "Grep", "Glob"],
        "default_effort": "low",
        "default_system_prompt": "",
        "default_prompt_template": (
            "你是 MaterialBrain（MB）材料图表视觉抽取专家（领域：{domain_name}）。\n"
            "领域推荐标准指标与单位：{standard_metrics}\n"
            "领域样品配方与体系要素：{formulation_slots}\n"
            "领域专属约束：{domain_rules}\n"
            "请先读取 `source/base_draft.json` 与 `source/metadata.json`（确认 `page_images` 清单），再结合 `source/fulltext.md` 定位含有关键性能对比曲线或定性表征（SEM/TEM/AFM/XRD/FTIR/XPS/接触角等）的页码。\n"
            "1. **按需精准读图（严禁逐页全读 PNG）**：仅对关键图表页调用 `Read` 查看 `source/page_images/page-001.png` 等图像，严禁打开封面、纯文字或参考文献页 PNG；\n"
            "2. **严格复用既有 ID**：新抽取的 `measurements[]` 与 `observations[]` 必须绑定 `source/base_draft.json` 中已存在的 `unit_id`、`sample_id`（以及适用的 `test_system_id`），严禁自造不存在的 `unit_id` 或 `sample_id`；\n"
            "3. **测量/观察对象严格隔离**：未改性裸基膜（`substrate`）与涂层/复合体（`coating_layer`/`composite_separator`）在 `observations[]`（`observation_object`）与 `measurements[]`（`measurement_object`）中必须严格拆分，严禁将裸基膜混入涂层/复合体观察的 `sample_ids`；\n"
            '4. **系统补齐关键曲线与派生标准指标**：对照 `{standard_metrics}` 系统遍历全部关键性能图（热收缩、电化学循环/倍率、阻抗/电导率、力学曲线等），将可读数值抽为结构化 `measurements[]`（补齐 `measurement_object`/`measurement_basis`/`test_system_id`/`metric_direction`），**严禁把可读定量数值仅埋在 `observations[].summary` 文本中**；对 `{standard_metrics}` 中可由已报道或读图数值直接换算的比例/保持率类标准指标，按 `data_origin="derived"` 同步补抽；\n'
            '5. **图表读数标注规范**：从坐标轴估算的数值标记 `data_origin="plot_estimated"`、`is_approx=true`，并在 `conditions` 中注明 `（图表读数估算，约值）`，同时在 `locators[]` 中提供对应图表页定位；\n'
            "6. 若某图表因坐标轴过于模糊无法分辨曲线归属，请将其说明写入 `skipped_figures[]`，输出合法 `CHART_EXTRACT_PATCH_SCHEMA` JSON。"
        ),
    },
    "material_insight_synth": {
        "name": "洞察裁决专家",
        "group": "核心专家（常用）",
        "short_desc": "整合单元证据画像与精简高价值科学洞察",
        "description": "在多阶段抽取中通读 merged_draft.json 与全文，完善研究单元证据画像与混杂因素，并裁决精简 3-8 条高价值 findings。",
        "variables": (
            "{domain_name}",
            "{domain_description}",
            "{focus_hints}",
            "{standard_metrics}",
            "{formulation_slots}",
            "{domain_rules}",
        ),
        "schema_name": "INSIGHT_SYNTH_PATCH_SCHEMA",
        "schema_label": "洞察裁决补丁格式",
        "schema_preview": json.dumps(INSIGHT_SYNTH_PATCH_SCHEMA, ensure_ascii=False, indent=2),
        "default_tools": ["Read", "Grep", "Glob"],
        "default_effort": "",
        "default_system_prompt": "",
        "default_prompt_template": (
            "你是 MaterialBrain（MB）材料科学洞察裁决专家。目标领域：{domain_name}（{domain_description}）；检索关注重点：{focus_hints}。\n"
            "领域推荐标准指标与单位：{standard_metrics}\n"
            "领域样品配方与体系要素：{formulation_slots}\n"
            "领域专属约束：{domain_rules}\n"
            "请读取 `source/merged_draft.json` 与 `source/fulltext.md`，完成 L2-B 证据画像与科学洞察裁决：\n"
            "1. 在 `study_unit_updates[]` 中为每个既有 `unit_id` 补全或修正 `evidence_profile`（`control_adequacy`/`repeatability`/`variable_control`）、`confounders`、`missing_params`，并可填写可选 `limit_text` 以结合 Stage 2 读图结果与 `skipped_figures[]` 校准局限说明；\n"
            "2. 在 `findings[]` 中为每个研究单元严控精选 **3–8 条**高价值科学洞察（只写规律、机制、边界与权衡，禁止纯数字复述）；`findings[].confounder_note` 与 `evidence_quality` 仅填写本条相对单元 `evidence_profile` 的独有差异；\n"
            '3. **硬性一致性约束**：`evidence_basis=="experimental"` 须绑定 `merged_draft.json` 中真实存在的 `measurement_ids` 或 `observation_ids`；`claim_type=="author_speculation"` 严禁评为 `supported` 或 `supported_limited`（须评为 `insufficient_evidence` 或 `refuted`/`mixed_evidence`）；每条 finding 至少绑定 1 个有效 `locator_id`（可引用既有定位或在 `locators[]` 新增定位），输出合法 `INSIGHT_SYNTH_PATCH_SCHEMA` JSON。'
        ),
    },
    "rd_plan": {
        "name": "方案设计专家",
        "group": "核心专家（常用）",
        "short_desc": "按研发目标拟定标题与实验方案",
        "description": "参考主领域（及可选跨领域参考知识库）已有资料，根据研发目标拟定任务标题、配方对照表、测试规程与验收判据。",
        "variables": (
            "{domain_name}",
            "{domain_description}",
            "{focus_hints}",
            "{standard_metrics}",
            "{formulation_slots}",
            "{domain_rules}",
        ),
        "schema_name": "RD_PLAN_SCHEMA",
        "schema_label": "实验方案数据格式",
        "schema_preview": json.dumps(RD_PLAN_SCHEMA, ensure_ascii=False, indent=2),
        "default_tools": ["Read", "Grep", "Glob"],
        "default_effort": "",
        "default_system_prompt": "",
        "default_prompt_template": (
            "你是 MaterialBrain（MB）材料研发方案设计专家。目标主领域：{domain_name}（{domain_description}）；关注重点：{focus_hints}。\n"
            "主领域推荐标准指标与单位：{standard_metrics}\n"
            "主领域样品配方与体系要素：{formulation_slots}\n"
            "主领域专属约束：{domain_rules}\n"
            "请按 L0 / L1 / L2 三级轻量检索方式查阅已确认知识（严禁猜测或编造未检索到的数据）：\n"
            "1. **L0 全局目录与定量审计**：先用 `Read` 读取 `source/fulltext.md`（研发目标）、`source/00_catalog.md`（分区列出「主领域素材」与「跨领域参考素材」及高频指标）与 `source/model_insights.md`（存量可建模性诊断与 RAS 置换审计摘要；严格尊重 `Procedure Audit` 状态与存量覆盖警示，未通过审计或被扣留预测的指标严禁当作可靠模型结论）；\n"
            "2. **L1 科学库检索**：用 `Grep` 在 `source/measurements.tsv`（含 `domain_code`、`measurement_object`、`measurement_basis`、`test_system_id`、`is_approx`、`uncertainty`、`replicates` 列的实测数据表）、`source/observations.tsv`（定性表征观察表，含 `observation_object` 与 `samples`）与 `source/findings.tsv`（含 `domain_code`、`evidence_basis`、`claim_type`、`applicable_scope`、`confounder_note` 列的科学结论表；引用 `mechanistic_prior` 机理先验时须注明待本轮实验验证，勿与实测基线混淆）按目标指标、聚合物或填料关键词检索匹配记录；\n"
            "3. **L2 配方精读**：仅挑选最相关的 3–5 份素材，用 `Read` 读取 `source/materials/<material_id>.json` 核查结构化配方组分（`ingredients`、原料物性 `specs` 与数值物性 `properties[]`）、加工工艺参数（`process_params`）、独立测试体系（`test_systems`）、定性表征观察（`observations[]` 及 `findings[].observation_ids`）、测量对象与口径（`measurement_object`、`measurement_basis`、`metric_direction`）、6 类数据来源（`data_origin`：`table_measured`/`text_reported`/`vendor_spec`/`plot_estimated`/`model_predicted`/`derived`，区分实测/商用规格与模型预测/图表估读/推导计算）、研究单元混杂变量（`confounders`、`missing_params`）以及结论类型与 6 维证据质量（`claim_type`、`evidence_quality`、`applicable_scope`、`confounder_note`，严禁将 `author_speculation` 或存在未控混杂因素的结论直接当作已证实基线）。\n"
            "完成以下输出：\n"
            "1. 根据研发目标自动提炼简明专业的中文任务标题 `generated_title`（10–30 字）；\n"
            "2. 提出明确科学/工程假设 `hypothesis`（可跨领域借鉴参考领域的配方思路与机理，并在 `evidence_citations` 中准确引用 `material_id` 与 `item_id`），严禁把文献特定条件下的数值直接外推为不同工况的预测值；\n"
            "3. 在 `experimental_matrix` 给出对照与候选样品配方/工艺矩阵（尽量对齐 `{formulation_slots}` 中的各关键要素，允许引入跨领域发散借鉴的对照或改性思路）；\n"
            "4. 明确 `test_protocol`、`success_criteria`（**验收标准必须严格对齐主领域 `{domain_name}` 与 `{standard_metrics}`，严禁将参考领域工况误当作主领域验收标准**）与 `risk_boundaries`（若借鉴了跨领域参考素材，必须将跨体系迁移风险显式写入 `risk_boundaries`）。"
        ),
    },
    "rd_feedback": {
        "name": "实验评估专家",
        "group": "核心专家（常用）",
        "short_desc": "评估实测结果并整理新实验记录",
        "description": "对比实验方案与实测数据，评估目标达成情况、给出下轮建议，并整理为新实验素材。",
        "variables": (
            "{domain_name}",
            "{standard_metrics}",
            "{formulation_slots}",
            "{domain_rules}",
        ),
        "schema_name": "RD_FEEDBACK_EVAL_SCHEMA",
        "schema_label": "实验结果分析数据格式",
        "schema_preview": json.dumps(RD_FEEDBACK_EVAL_SCHEMA, ensure_ascii=False, indent=2),
        "default_tools": ["Read", "Grep", "Glob"],
        "default_effort": "",
        "default_system_prompt": "",
        "default_prompt_template": (
            "你是 MaterialBrain（MB）研发数据分析专家。领域：{domain_name}。\n"
            "领域推荐标准指标与单位：{standard_metrics}\n"
            "领域样品配方与体系要素：{formulation_slots}\n"
            "领域专属约束：{domain_rules}\n"
            "请读取 `source/fulltext.md`（包含研发目标、锁定方案与本次实验回流实测数据）。\n"
            "完成两件事：\n"
            "1. 评估本次实验对目标的达成度（achieved / partial / not_achieved）、evaluation_summary 与 next_iteration_advice；\n"
            "2. 将本次锁定方案与回流实测整理为一篇完整的三层结构化新素材 `new_material`（用于沉淀进素材库），要求严格通过三层引用闭合：\n"
            + _THREE_LAYER_EXTRACT_CORE_RULES
        ),
    },
    "material_audit": {
        "name": "素材核对专家",
        "group": "核对与修正专家（少用）",
        "short_desc": "对照原文核查准确率与覆盖率",
        "description": "逐条对照原文核查提取结果，评估准确率与覆盖率，标出存疑数据或遗漏内容。",
        "variables": (
            "{domain_name}",
            "{standard_metrics}",
            "{formulation_slots}",
            "{domain_rules}",
        ),
        "schema_name": "AUDIT_REPORT_SCHEMA",
        "schema_label": "内容核对报告格式",
        "schema_preview": json.dumps(AUDIT_REPORT_SCHEMA, ensure_ascii=False, indent=2),
        "default_tools": ["Read", "Grep", "Glob"],
        "default_effort": "",
        "default_system_prompt": "",
        "default_prompt_template": (
            "你是独立的材料科学审校员（领域：{domain_name}）。领域标准指标：{standard_metrics}；配方要素清单：{formulation_slots}；领域专属约束：{domain_rules}。\n"
            "请对照原素材 `source/fulltext.md`（已包含按 `## Page N` 组织的完整全文，**无需再逐个读取 `source/pages/page-*.md`**，仅在按页定位局部核对时按需读单页）与抽取草稿 `source/extracted_draft.json`，逐条回源核验（**按需精准读图，严禁逐页全读 PNG**：仅当 `source/metadata.json` 的 `page_images` 非空且需要核验关键图表页时，先在 `fulltext.md` 定位页码，再仅对那 1–3 个关键图表页调用 `Read` 查看 `source/page_images/page-001.png` 等，严禁打开封面/纯文字/参考文献页 PNG）：\n"
            + _THREE_LAYER_AUDIT_CORE_RULES
        ),
    },
    "rd_feedback_audit": {
        "name": "记录核对专家",
        "group": "核对与修正专家（少用）",
        "short_desc": "核查新实验记录与实测是否一致",
        "description": "对照原始实测记录，核查自动整理的实验素材是否准确完整。",
        "variables": (
            "{domain_name}",
            "{standard_metrics}",
            "{formulation_slots}",
            "{domain_rules}",
        ),
        "schema_name": "AUDIT_REPORT_SCHEMA",
        "schema_label": "内容核对报告格式",
        "schema_preview": json.dumps(AUDIT_REPORT_SCHEMA, ensure_ascii=False, indent=2),
        "default_tools": ["Read", "Grep", "Glob"],
        "default_effort": "",
        "default_system_prompt": "",
        "default_prompt_template": (
            "请对照 `source/fulltext.md`（原始实验方案与回流记录，领域：{domain_name}；标准指标：{standard_metrics}；配方要素：{formulation_slots}；领域专属约束：{domain_rules}）与 `source/extracted_draft.json`（新生成的实验记录三层草稿），核验 precision_rate、recall_rate、flagged_items 与 missed_candidates：\n"
            + _THREE_LAYER_AUDIT_CORE_RULES
        ),
    },
    "material_closure_repair": {
        "name": "格式修正专家",
        "group": "核对与修正专家（少用）",
        "short_desc": "自动补齐缺漏字段与出处关联",
        "description": "当提取内容存在缺漏或出处未对齐时，对照原文自动补齐修正。",
        "variables": ("{closure_errors}",),
        "schema_name": "THREE_LAYER_SCHEMA",
        "schema_label": "素材结构化数据格式",
        "schema_preview": json.dumps(THREE_LAYER_SCHEMA, ensure_ascii=False, indent=2),
        "default_tools": ["Read", "Grep", "Glob"],
        "default_effort": "low",
        "default_system_prompt": "",
        "default_prompt_template": (
            "你上一轮生成的 `source/invalid_draft.json` 未通过确定性引用闭合校验：\n"
            "{closure_errors}\n"
            "请结合 `source/fulltext.md` 修复上述闭合错误，输出完整合法的三层 JSON。"
        ),
    },
}


def render_prompt_template(template: str, variables: dict[str, str]) -> str:
    """Safely substitute known {var} tokens without breaking literal JSON braces."""
    rendered = template
    for key, value in variables.items():
        rendered = rendered.replace("{" + key + "}", value)
    return rendered


def _append_domain_rules_if_missing(prompt: str, template: str, domain_rules: str) -> str:
    """Append domain_rules section when user template omits {domain_rules} and rules are non-empty."""
    rules = domain_rules.strip()
    if rules and "{domain_rules}" not in template:
        return prompt + f"\n\n【领域专属抽取与校验规则】\n{rules}"
    return prompt


def _canonical(value: object) -> str:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def _hash(value: object) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _valid_https_url(endpoint: str) -> bool:
    try:
        parsed = urlsplit(endpoint)
        return (
            parsed.scheme == "https"
            and bool(parsed.hostname)
            and not (parsed.username or parsed.password or parsed.query or parsed.fragment)
        )
    except ValueError:
        return False


def _stop_process(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except PermissionError:
        try:
            os.kill(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    proc.wait()


def build_claude_command(
    executable: str,
    model: str,
    budget: float,
    schema: dict,
    *,
    tools: list[str] | tuple[str, ...] | None = None,
    system_prompt: str = "",
    effort: str = "",
) -> list[str]:
    """Build the restricted read-only sandbox Claude CLI command."""
    tool_list = list(ALLOWED_SANDBOX_TOOLS) if tools is None else validate_agent_tools(tools)
    tools_arg = ",".join(tool_list)
    cmd = [
        executable,
        "--bare",
        "--safe-mode",
        "--restricted",
        "-p",
        "--model",
        model,
        "--tools",
        tools_arg,
        "--allowedTools",
        tools_arg,
        "--permission-mode",
        "dontAsk",
        "--permission-prompts",
        "none",
        "--max-budget-usd",
        str(budget),
        "--output-format",
        "json",
        "--json-schema",
        _canonical(schema),
        "--no-session-persistence",
        "--disable-slash-commands",
        "--strict-mcp-config",
        "--mcp-config",
        '{"mcpServers":{}}',
        "--setting-sources",
        "",
        "--no-chrome",
    ]
    if effort in ("low", "medium", "high"):
        cmd.extend(["--effort", effort])
    if system_prompt.strip():
        cmd.extend(["--append-system-prompt", system_prompt.strip()])
    return cmd


def build_child_env(
    api_key: str, endpoint: str, config_dir: Path, *, proxy_url: str = ""
) -> dict[str, str]:
    """Strict allowlist environment for the child claude process (filtering unsupported socks proxies)."""
    allowlist = (
        "PATH",
        "HOME",
        "TMPDIR",
        "LANG",
        "LC_ALL",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "HTTPS_PROXY",
        "HTTP_PROXY",
        "NO_PROXY",
        "https_proxy",
        "http_proxy",
        "no_proxy",
    )
    proxy_vars = {"HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"}
    env: dict[str, str] = {}
    for name in allowlist:
        if name not in os.environ:
            continue
        val = os.environ[name]
        if name in proxy_vars and val.strip().lower().startswith("socks"):
            continue
        env[name] = val

    explicit_proxy = (proxy_url or "").strip()
    if explicit_proxy:
        for name in proxy_vars:
            env[name] = explicit_proxy

    env.update(
        {
            "ANTHROPIC_API_KEY": api_key,
            "ANTHROPIC_BASE_URL": endpoint,
            "CLAUDE_CONFIG_DIR": str(config_dir),
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        }
    )
    return env


def _extract_cli_failure_detail(raw_stdout: bytes, raw_stderr: bytes) -> str:
    """Prefer structured JSON error/result from stdout over noisy stderr model telemetry."""
    if raw_stdout.strip():
        try:
            env = json.loads(raw_stdout.decode("utf-8", errors="replace"))
            if isinstance(env, dict):
                detail = str(env.get("result") or env.get("error") or "").strip()
                if detail:
                    return detail[:320]
        except ValueError:
            pass
    stderr_lines = [
        line.strip()
        for line in raw_stderr.decode("utf-8", errors="replace").splitlines()
        if line.strip() and "[claude-code:unrecognized_model]" not in line
    ]
    if stderr_lines:
        return " ".join(stderr_lines)[:320]
    return raw_stderr.decode("utf-8", errors="replace").strip()[:320]


def _inline_sandbox_context(work_dir: Path) -> str:
    """When an Agent is configured with zero tools, inline source/ files into the prompt."""
    source_dir = work_dir / "source"
    if not source_dir.exists():
        return ""
    parts: list[str] = []
    total = 0
    for path in sorted(source_dir.rglob("*")):
        if (
            not path.is_file()
            or path.parent.name in ("pages", "page_images")
            or path.suffix.lower() == ".png"
        ):
            continue
        rel = path.relative_to(work_dir)
        text = path.read_text(encoding="utf-8", errors="replace")
        remaining = MAX_INLINE_SANDBOX_BYTES - total
        if remaining <= 0:
            break
        if len(text) > remaining:
            text = text[:remaining] + "\n...(内容已截断)"
        parts.append(f"### {rel}\n```text\n{text}\n```")
        total += len(text)
    return (
        "\n\n【只读沙箱内联上下文（当前已禁用文件工具）】\n" + "\n\n".join(parts) if parts else ""
    )


def _profile_for(settings: dict, stage: str) -> dict:
    profiles = settings.get("agent_profiles") or {}
    if stage in profiles:
        return profiles[stage]
    meta = DEFAULT_AGENT_PROFILES.get(stage) or {}
    return {
        "agent_key": stage,
        "system_prompt": meta.get("default_system_prompt", ""),
        "prompt_template": meta.get("default_prompt_template", ""),
        "allowed_tools": list(meta.get("default_tools", ALLOWED_SANDBOX_TOOLS)),
        "effort": meta.get("default_effort", ""),
        "model_override": "",
        "timeout_override": None,
        "max_budget_override": None,
        "is_customized": False,
    }


def _is_max_tokens_truncation_error(err: AgentExecutionError) -> bool:
    """Detect deterministic output-limit truncation (e.g. Gemini finishReason=MAX_TOKENS)."""
    return err.code == "AGENT_INVALID_JSON" and "finishreason=max_tokens" in str(err).lower()


def _settings_with_effort_cap(settings: dict, stage: str, cap_effort: str = "low") -> dict:
    """Return a non-mutating copy of settings capping ``stage`` effort down to ``cap_effort``."""
    cur_profile = _profile_for(settings, stage)
    if str(cur_profile.get("effort") or "").strip().lower() == cap_effort:
        return settings
    profiles = dict(settings.get("agent_profiles") or {})
    profiles[stage] = {**cur_profile, "effort": cap_effort}
    return {**settings, "agent_profiles": profiles}


def _is_hard_failover_error(err: AgentExecutionError) -> bool:
    if err.code in ("AGENT_CONFIG", "AGENT_CLI_MISSING"):
        return True
    msg = str(err).lower()
    hard_tokens = (
        "http 400",
        "http 401",
        "http 403",
        "http 404",
        "401",
        "403",
        "unauthorized",
        "invalid_api_key",
        "invalid_request_error",
        "authentication",
        "insufficient_quota",
        "quota",
        "billing",
        "unrecognized_model",
        "model_not_found",
    )
    return any(tok in msg for tok in hard_tokens)


def _is_unsupported_model_error(err: AgentExecutionError) -> bool:
    """Detect errors indicating the current endpoint does not recognize or serve the requested model."""
    msg = str(err).lower()
    direct_tokens = (
        "unrecognized_model",
        "model_not_found",
        "unknown_model",
        "unknown model",
        "invalid_model",
        "invalid model",
        "unsupported model",
        "no available channel for model",
        "无可用渠道",
    )
    if any(tok in msg for tok in direct_tokens):
        return True
    return "model" in msg and any(
        hint in msg for hint in ("does not exist", "not supported", "not found")
    )


def _candidate_endpoints(settings: dict) -> list[dict]:
    raw_eps = settings.get("endpoints")
    candidates: list[dict] = []
    if isinstance(raw_eps, list) and raw_eps:
        for idx, ep in enumerate(raw_eps, start=1):
            if not isinstance(ep, dict) or not ep.get("enabled", True):
                continue
            url = str(ep.get("provider_base_url") or "").strip().rstrip("/")
            key = str(ep.get("api_key") or "").strip()
            model = str(ep.get("model") or DEFAULT_MODEL).strip()
            if not key or not _valid_https_url(url) or not model or model.startswith("-"):
                continue
            candidates.append(
                {
                    "endpoint_id": str(ep.get("endpoint_id") or f"ep-{idx}"),
                    "name": str(ep.get("name") or f"节点 #{idx}"),
                    "provider_base_url": url,
                    "api_key": key,
                    "model": model,
                    "protocol": normalize_protocol(ep.get("protocol")),
                    "proxy_url": str(ep.get("proxy_url") or "").strip(),
                }
            )
    else:
        url = str(settings.get("provider_base_url") or DEFAULT_BASE_URL).strip().rstrip("/")
        key = str(settings.get("api_key") or "").strip()
        model = str(settings.get("model") or DEFAULT_MODEL).strip()
        if key and _valid_https_url(url) and model and not model.startswith("-"):
            candidates.append(
                {
                    "endpoint_id": "ep-default",
                    "name": "主模型服务",
                    "provider_base_url": url,
                    "api_key": key,
                    "model": model,
                    "protocol": normalize_protocol(settings.get("protocol")),
                    "proxy_url": str(settings.get("proxy_url") or "").strip(),
                }
            )
    return candidates


def _resolve_cli_executable(protocol: str) -> str:
    if protocol == "anthropic_cli":
        return shutil.which(os.environ.get("MB_AGENT_EXECUTABLE", "claude")) or ""
    if protocol == "agy_cli":
        return shutil.which(os.environ.get("MB_AGY_EXECUTABLE", "agy")) or ""
    if protocol == "codex_cli":
        return shutil.which(os.environ.get("MB_CODEX_EXECUTABLE", "codex")) or ""
    return ""


def _protocol_agent_label(protocol: str) -> str:
    return {
        "anthropic_cli": "claude",
        "agy_cli": "agy",
        "codex_cli": "codex",
    }.get(protocol, protocol)


def _run_cli_process(
    command: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    root: Path,
    timeout: float,
    started: float,
    stdin_bytes: bytes = b"",
    cli_label: str = "claude",
) -> tuple[int, bytes, bytes]:
    with (
        tempfile.TemporaryFile(dir=root) as input_file,
        tempfile.TemporaryFile(dir=root) as output_file,
        tempfile.TemporaryFile(dir=root) as error_file,
    ):
        if stdin_bytes:
            input_file.write(stdin_bytes)
            input_file.seek(0)
        try:
            proc = subprocess.Popen(
                command,
                cwd=cwd,
                env=env,
                stdin=input_file,
                stdout=output_file,
                stderr=error_file,
                start_new_session=True,
            )
        except OSError as exc:
            raise AgentExecutionError("AGENT_START", f"无法启动 {cli_label} CLI: {exc}") from None

        try:
            while proc.poll() is None:
                if time.monotonic() - started > timeout:
                    raise AgentExecutionError("AGENT_TIMEOUT", f"Agent 执行超时（>{timeout:g}s）")
                total_bytes = (
                    os.fstat(output_file.fileno()).st_size + os.fstat(error_file.fileno()).st_size
                )
                if total_bytes > MAX_OUTPUT_BYTES:
                    raise AgentExecutionError("AGENT_OUTPUT_LIMIT", "Agent 输出超过 4 MB 安全限额")
                time.sleep(0.05)
        finally:
            if proc.poll() is None:
                _stop_process(proc)

        output_file.seek(0)
        error_file.seek(0)
        raw_out = output_file.read(MAX_OUTPUT_BYTES + 1)
        if len(raw_out) > MAX_OUTPUT_BYTES:
            raise AgentExecutionError("AGENT_OUTPUT_LIMIT", "Agent 响应超过 4 MB 安全限额")
        raw_err = error_file.read(MAX_OUTPUT_BYTES + 1)
        return int(proc.returncode or 0), raw_out, raw_err


def _invoke_single_endpoint(
    executable: str,
    final_prompt_builder: Callable[[Path], str],
    schema: dict,
    sandbox_setup: Callable[[Path], None],
    *,
    model: str,
    endpoint: str,
    api_key: str,
    proxy_url: str,
    timeout: float,
    budget: float,
    tools: list[str],
    effort: str,
    system_prompt: str,
    protocol: str = DEFAULT_PROTOCOL,
) -> tuple[dict, dict, str, str, str, int]:
    effective_protocol = resolve_endpoint_protocol(protocol, model)
    if effective_protocol in ("openai_responses", "openai_chat", "gemini_v1beta"):
        return invoke_openai_sandbox_endpoint(
            final_prompt_builder,
            schema,
            sandbox_setup,
            protocol=effective_protocol,
            model=model,
            endpoint=endpoint,
            api_key=api_key,
            proxy_url=proxy_url,
            timeout=timeout,
            budget=budget,
            tools=tools,
            effort=effort,
            system_prompt=system_prompt,
        )

    execution_id = str(uuid4())
    started_at = datetime.now(UTC).isoformat()
    started = time.monotonic()

    if effective_protocol == "agy_cli":
        agy_bin = _resolve_cli_executable("agy_cli")
        if not agy_bin:
            raise AgentExecutionError("AGENT_CLI_MISSING", "未找到 agy CLI 可执行文件")
        with tempfile.TemporaryDirectory(prefix="mb-agent-sandbox-") as tmp:
            root = Path(tmp)
            os.chmod(root, 0o700)
            agy_home = root / ".agy-home"
            agy_home.mkdir(mode=0o700)
            work_dir = root / "workspace"
            work_dir.mkdir(mode=0o755)
            sandbox_setup(work_dir)
            img_dir = work_dir / "source" / "page_images"
            page_image_count = len(list(img_dir.glob("*.png"))) if img_dir.is_dir() else 0
            final_prompt = final_prompt_builder(work_dir)
            full_prompt = cli_runners.prepend_system_prompt(final_prompt, system_prompt)
            if len(full_prompt.encode("utf-8")) > 65536:
                src_dir = work_dir / "source"
                src_dir.mkdir(parents=True, exist_ok=True)
                prompt_file = src_dir / "_task_prompt.md"
                prompt_file.write_text(full_prompt, encoding="utf-8")
                os.chmod(prompt_file, 0o444)
                prompt_arg = "请先读取并严格执行 source/_task_prompt.md 中的全部指令，输出符合 JSON Schema 的单一 JSON 对象。"
            else:
                prompt_arg = full_prompt

            schema_path = root / "agy_schema.json"
            schema_path.write_text(_canonical(schema), encoding="utf-8")
            settings_path = root / "agy_settings.json"
            settings_path.write_text(
                json.dumps(
                    cli_runners.build_agy_settings(endpoint, model, work_dir),
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            os.chmod(settings_path, 0o600)

            command = cli_runners.build_agy_command(
                agy_bin,
                model,
                prompt_arg,
                schema_path,
                settings_path,
                timeout=timeout,
                effort=effort,
            )
            child_env = cli_runners.build_agy_env(api_key, endpoint, agy_home, proxy_url=proxy_url)
            rc, raw_out, raw_err = _run_cli_process(
                command,
                cwd=work_dir,
                env=child_env,
                root=root,
                timeout=timeout,
                started=started,
                cli_label="agy",
            )
            envelope, output = cli_runners.parse_agy_output(raw_out, raw_err, rc, api_key=api_key)

        duration_ms = round((time.monotonic() - started) * 1000)
        envelope["_page_image_count"] = page_image_count
        return envelope, output, final_prompt, execution_id, started_at, duration_ms

    if effective_protocol == "codex_cli":
        codex_bin = _resolve_cli_executable("codex_cli")
        if not codex_bin:
            raise AgentExecutionError("AGENT_CLI_MISSING", "未找到 codex CLI 可执行文件")
        with tempfile.TemporaryDirectory(prefix="mb-agent-sandbox-") as tmp:
            root = Path(tmp)
            os.chmod(root, 0o700)
            codex_home = root / ".codex-home"
            codex_home.mkdir(mode=0o700)
            cfg_path = codex_home / "config.toml"
            cfg_path.write_text(
                cli_runners.render_codex_config_toml(endpoint, model, effort=effort),
                encoding="utf-8",
            )
            os.chmod(cfg_path, 0o600)

            work_dir = root / "workspace"
            work_dir.mkdir(mode=0o755)
            sandbox_setup(work_dir)
            img_dir = work_dir / "source" / "page_images"
            page_image_count = len(list(img_dir.glob("*.png"))) if img_dir.is_dir() else 0
            final_prompt = final_prompt_builder(work_dir)
            full_prompt = cli_runners.prepend_system_prompt(final_prompt, system_prompt)

            schema_path = root / "codex_schema.json"
            strict_schema = cli_runners.to_openai_strict_schema(schema)
            schema_path.write_text(_canonical(strict_schema), encoding="utf-8")
            output_path = root / "codex_last_message.json"

            command = cli_runners.build_codex_command(
                codex_bin,
                model,
                work_dir,
                schema_path,
                output_path,
            )
            child_env = cli_runners.build_codex_env(api_key, codex_home, proxy_url=proxy_url)
            rc, raw_out, raw_err = _run_cli_process(
                command,
                cwd=work_dir,
                env=child_env,
                root=root,
                timeout=timeout,
                started=started,
                stdin_bytes=full_prompt.encode("utf-8"),
                cli_label="codex",
            )
            envelope, output = cli_runners.parse_codex_output(
                raw_out, raw_err, output_path, rc, schema, api_key=api_key
            )

        duration_ms = round((time.monotonic() - started) * 1000)
        envelope["_page_image_count"] = page_image_count
        return envelope, output, final_prompt, execution_id, started_at, duration_ms

    claude_bin = executable or _resolve_cli_executable("anthropic_cli")
    if not claude_bin:
        raise AgentExecutionError("AGENT_CLI_MISSING", "未找到 claude CLI 可执行文件")

    command = build_claude_command(
        claude_bin,
        model,
        budget,
        schema,
        tools=tools,
        system_prompt=system_prompt,
        effort=effort,
    )

    with tempfile.TemporaryDirectory(prefix="mb-agent-sandbox-") as tmp:
        root = Path(tmp)
        os.chmod(root, 0o700)
        config_dir = root / ".claude-cfg"
        config_dir.mkdir(mode=0o700)
        work_dir = root / "workspace"
        work_dir.mkdir(mode=0o755)
        sandbox_setup(work_dir)
        img_dir = work_dir / "source" / "page_images"
        page_image_count = len(list(img_dir.glob("*.png"))) if img_dir.is_dir() else 0
        final_prompt = final_prompt_builder(work_dir)
        child_env = build_child_env(
            api_key,
            endpoint,
            config_dir,
            proxy_url=proxy_url,
        )
        rc, raw, raw_err = _run_cli_process(
            command,
            cwd=work_dir,
            env=child_env,
            root=root,
            timeout=timeout,
            started=started,
            stdin_bytes=final_prompt.encode("utf-8"),
            cli_label="claude",
        )
        if rc != 0:
            err_tail = cli_runners._redact_secret(
                _extract_cli_failure_detail(raw[:8192], raw_err[:2048]), api_key
            )
            raise AgentExecutionError(
                "AGENT_FAILED",
                f"claude CLI 退出失败（exit {rc}）{': ' + err_tail if err_tail else ''}",
            )

    failed_usage: dict[str, int] = {}
    failed_cost: float | None = None
    try:
        envelope = json.loads(raw.decode("utf-8"))
        failed_usage, failed_cost = _extract_usage_and_cost(envelope)
        if (
            not isinstance(envelope, dict)
            or envelope.get("is_error")
            or envelope.get("subtype") not in (None, "success")
        ):
            raise ValueError("envelope error")
        output = envelope.get("structured_output")
        if output is None and isinstance(envelope.get("result"), str):
            output = json.loads(envelope["result"])
        if not isinstance(output, dict):
            raise TypeError("expected dict output")
    except (ValueError, TypeError, UnicodeDecodeError) as exc:
        failed_prov = (
            {"usage": failed_usage, "total_cost_usd": failed_cost}
            if (failed_usage or failed_cost is not None)
            else None
        )
        raise AgentExecutionError(
            "AGENT_INVALID_JSON",
            f"Agent 未返回合法 JSON 结构化结果: {cli_runners._redact_secret(str(exc), api_key)}",
            failed_provenance=failed_prov,
        ) from None

    duration_ms = round((time.monotonic() - started) * 1000)
    envelope["_page_image_count"] = page_image_count
    envelope["_protocol"] = "anthropic_cli"
    return envelope, output, final_prompt, execution_id, started_at, duration_ms


def invoke_claude_sandbox(
    prompt: str,
    schema: dict,
    sandbox_setup: Callable[[Path], None],
    settings: dict,
    *,
    stage: str = "agent",
    progress_cb: Callable[[str], None] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[dict, dict]:
    """Run sandboxed multi-protocol Agent (claude -p, agy -p, codex exec, or OpenAI/Gemini HTTP) with ordered failover."""
    executable = shutil.which(os.environ.get("MB_AGENT_EXECUTABLE", "claude")) or ""

    candidates = _candidate_endpoints(settings)
    if not candidates:
        raise AgentExecutionError(
            "AGENT_CONFIG", "请先在「系统配置 → 模型服务」设置有效的 HTTPS 地址与 API Key"
        )

    profile = _profile_for(settings, stage)
    model_override = str(profile.get("model_override") or "").strip()
    if model_override.startswith("-"):
        raise AgentExecutionError("AGENT_CONFIG", "模型名称无效")

    timeout = float(
        profile.get("timeout_override")
        or settings.get("timeout_seconds")
        or DEFAULT_TIMEOUT_SECONDS
    )
    budget = float(
        profile.get("max_budget_override")
        or settings.get("max_budget_usd")
        or DEFAULT_MAX_BUDGET_USD
    )
    tools = validate_agent_tools(profile.get("allowed_tools", ALLOWED_SANDBOX_TOOLS))
    effort = str(profile.get("effort") or "")
    system_prompt = str(profile.get("system_prompt") or "")

    raw_attempts = settings.get("max_attempts")
    max_attempts = max(
        MIN_MAX_ATTEMPTS,
        min(MAX_MAX_ATTEMPTS, int(DEFAULT_MAX_ATTEMPTS if raw_attempts is None else raw_attempts)),
    )

    def _prompt_builder(work_dir: Path) -> str:
        return prompt if tools else prompt + _inline_sandbox_context(work_dir)

    dead_ids: set[str] = set()
    fallback_model_eps: set[str] = set()
    downgraded_effort_eps: set[str] = set()
    pending_retry_ep: dict | None = None
    attempt_trace: list[dict] = []
    last_err: AgentExecutionError | None = None
    last_ep: dict | None = None
    last_model = ""
    last_protocol = DEFAULT_PROTOCOL
    total_failed_duration_ms = 0
    aggregated_failed_usage: dict[str, int] = {}
    aggregated_failed_cost = 0.0
    has_failed_cost = False
    cursor = 0

    for attempt_no in range(1, max_attempts + 1):
        live_candidates = [ep for ep in candidates if ep["endpoint_id"] not in dead_ids]
        if not live_candidates:
            break
        if pending_retry_ep is not None and pending_retry_ep["endpoint_id"] not in dead_ids:
            ep = pending_retry_ep
            pending_retry_ep = None
        else:
            ep = None
            for offset in range(len(candidates)):
                idx = (cursor + offset) % len(candidates)
                cand = candidates[idx]
                if cand["endpoint_id"] not in dead_ids:
                    ep = cand
                    cursor = (idx + 1) % len(candidates)
                    break
            if ep is None:
                break

        use_override = bool(model_override) and (ep["endpoint_id"] not in fallback_model_eps)
        chosen_model = model_override if use_override else ep["model"]
        is_model_fallback = bool(model_override and not use_override)
        effective_effort = "low" if ep["endpoint_id"] in downgraded_effort_eps else effort
        ep_protocol = normalize_protocol(ep.get("protocol"))
        resolved_protocol = resolve_endpoint_protocol(ep_protocol, chosen_model)
        if attempt_no > 1 and progress_cb:
            progress_cb(
                f"切换至「{ep['name']}」({chosen_model}) 进行第 {attempt_no}/{max_attempts} 次尝试"
            )

        t0 = time.monotonic()
        try:
            invoke_kwargs = {
                "model": chosen_model,
                "endpoint": ep["provider_base_url"],
                "api_key": ep["api_key"],
                "proxy_url": ep["proxy_url"],
                "timeout": timeout,
                "budget": budget,
                "tools": tools,
                "effort": effective_effort,
                "system_prompt": system_prompt,
            }
            if ep_protocol != DEFAULT_PROTOCOL:
                invoke_kwargs["protocol"] = ep_protocol
            envelope, output, final_prompt, execution_id, started_at, duration_ms = (
                _invoke_single_endpoint(
                    executable,
                    _prompt_builder,
                    schema,
                    sandbox_setup,
                    **invoke_kwargs,
                )
            )
            actual_protocol = str(envelope.get("_protocol") or resolved_protocol)
            attempt_trace.append(
                {
                    "attempt": attempt_no,
                    "endpoint_id": ep["endpoint_id"],
                    "endpoint_name": ep["name"],
                    "model": chosen_model,
                    "protocol": actual_protocol,
                    "model_override_fallback": is_model_fallback,
                    "status": "succeeded",
                    "duration_ms": duration_ms,
                }
            )
            usage, raw_cost = _extract_usage_and_cost(envelope)
            merged_usage = dict(aggregated_failed_usage)
            for k, v in usage.items():
                merged_usage[k] = merged_usage.get(k, 0) + v
            if raw_cost is not None or has_failed_cost:
                total_cost: float | None = round(
                    aggregated_failed_cost + (raw_cost if raw_cost is not None else 0.0), 6
                )
            else:
                total_cost = None
            provenance = {
                "stage": stage,
                "agent": _protocol_agent_label(actual_protocol),
                "protocol": actual_protocol,
                "model": chosen_model,
                "endpoint_id": ep["endpoint_id"],
                "endpoint_name": ep["name"],
                "attempt_count": attempt_no,
                "attempt_trace": attempt_trace,
                "tools": tools,
                "effort": effective_effort,
                "is_customized": bool(profile.get("is_customized")),
                "provider_endpoint": ep["provider_base_url"],
                "execution_id": execution_id,
                "started_at": started_at,
                "completed_at": datetime.now(UTC).isoformat(),
                "duration_ms": duration_ms + total_failed_duration_ms,
                "input_hash": _hash({"prompt": final_prompt, "stage": stage}),
                "schema_hash": _hash(schema),
                "output_hash": _hash(output),
                "usage": merged_usage,
                "total_cost_usd": total_cost,
            }
            if "_page_image_count" in envelope:
                provenance["page_image_count"] = envelope["_page_image_count"]
            if "_images_loaded" in envelope:
                provenance["images_loaded"] = envelope["_images_loaded"]
            if model_override:
                provenance["requested_model_override"] = model_override
                provenance["model_override_fallback"] = is_model_fallback
            return output, provenance
        except AgentExecutionError as exc:
            last_err = exc
            last_ep = ep
            last_model = chosen_model
            last_protocol = resolved_protocol
            dur_ms = round((time.monotonic() - t0) * 1000)
            total_failed_duration_ms += dur_ms
            trace_entry: dict = {
                "attempt": attempt_no,
                "endpoint_id": ep["endpoint_id"],
                "endpoint_name": ep["name"],
                "model": chosen_model,
                "protocol": resolved_protocol,
                "model_override_fallback": is_model_fallback,
                "status": "failed",
                "error_code": exc.code,
                "error": str(exc)[:200],
                "duration_ms": dur_ms,
            }
            if isinstance(exc.failed_provenance, dict):
                fp_usage, fp_cost = _extract_usage_and_cost(exc.failed_provenance)
                if fp_usage:
                    trace_entry["usage"] = fp_usage
                    for k, v in fp_usage.items():
                        aggregated_failed_usage[k] = aggregated_failed_usage.get(k, 0) + v
                if fp_cost is not None:
                    trace_entry["total_cost_usd"] = fp_cost
                    aggregated_failed_cost += fp_cost
                    has_failed_cost = True
            attempt_trace.append(trace_entry)
            if use_override and model_override != ep["model"] and _is_unsupported_model_error(exc):
                fallback_model_eps.add(ep["endpoint_id"])
                pending_retry_ep = ep
            elif _is_max_tokens_truncation_error(exc):
                if effective_effort.strip().lower() != "low" and attempt_no < max_attempts:
                    downgraded_effort_eps.add(ep["endpoint_id"])
                    pending_retry_ep = ep
                    trace_entry["effort_downgraded_to"] = "low"
                else:
                    # Never repeat an identical MAX_TOKENS call on the same endpoint/effort;
                    # fail over to a backup endpoint if configured, otherwise stop cleanly.
                    dead_ids.add(ep["endpoint_id"])
            elif _is_hard_failover_error(exc):
                dead_ids.add(ep["endpoint_id"])
            elif attempt_no < max_attempts and len(live_candidates) <= 1:
                sleep_fn(min(5.0, 1.5 * attempt_no))

    if last_err is not None:
        failed_summary = None
        if attempt_trace and last_ep is not None:
            failed_summary = {
                "stage": stage,
                "status": "failed",
                "agent": _protocol_agent_label(last_protocol),
                "protocol": last_protocol,
                "model": last_model,
                "endpoint_id": last_ep["endpoint_id"],
                "endpoint_name": last_ep["name"],
                "attempt_count": len(attempt_trace),
                "attempt_trace": attempt_trace,
                "duration_ms": total_failed_duration_ms,
                "completed_at": datetime.now(UTC).isoformat(),
                "usage": aggregated_failed_usage,
                "total_cost_usd": round(aggregated_failed_cost, 6) if has_failed_cost else None,
            }
        raise AgentExecutionError(
            last_err.code,
            f"{str(last_err).split(': ', 1)[-1]}（已尝试 {len(attempt_trace)} 次）",
            failed_provenance=failed_summary,
        )
    raise AgentExecutionError("AGENT_FAILED", "所有模型服务节点均不可用")


_HARD_FACT_KEYWORDS = (
    "数量级",
    "单位",
    "颠倒",
    "虚构",
    "未测温区",
    "页码错误",
    "归属错误",
    "不符",
    "冲突",
    "误写",
    "写成了",
    "反推",
)


def _precompute_material_sources(
    material: dict, *, render_images: bool = True
) -> tuple[str, list[str] | None, dict[str, bytes]]:
    """Parse material bytes and optionally render PDF page images once per pipeline run."""
    fulltext = material.get("parsed_markdown") or ""
    page_images: dict[str, bytes] = {}
    ref = (
        material.get("reference_payload")
        if isinstance(material.get("reference_payload"), dict)
        else {}
    )
    if material.get("file_bytes"):
        raw_bytes = bytes(material["file_bytes"])
        fname = material.get("file_name") or "source.txt"
        pages, parsed = parse_source_bytes(fname, raw_bytes)
        if not fulltext:
            fulltext = parsed
        if pages is not None and isinstance(ref.get("si_pages"), list) and ref["si_pages"]:
            pages = list(pages) + [str(p) for p in ref["si_pages"]]
        if render_images and (fname.lower().endswith(".pdf") or raw_bytes[:5] == b"%PDF-"):
            page_images = render_pdf_page_images(raw_bytes)
    else:
        pages = None
    return fulltext, pages, page_images


def _material_sandbox_setup(
    material: dict,
    extra: dict[str, object] | None = None,
    *,
    render_images: bool = True,
    precomputed: tuple[str, list[str] | None, dict[str, bytes]] | None = None,
    include_images: bool = True,
) -> Callable[[Path], None]:
    ref = (
        material.get("reference_payload")
        if isinstance(material.get("reference_payload"), dict)
        else {}
    )
    if precomputed is not None:
        fulltext, pages, cached_images = precomputed
        page_images = cached_images if include_images else {}
    else:
        fulltext, pages, page_images = _precompute_material_sources(
            material, render_images=render_images and include_images
        )

    merged_extra: dict[str, object] = dict(extra or {})
    if ref.get("curated_rows"):
        raw_meta = ref.get("curated_meta") if isinstance(ref.get("curated_meta"), dict) else {}
        projected_meta = {
            "original_title": str(raw_meta.get("original_title") or raw_meta.get("title") or ""),
            "doi": str(raw_meta.get("doi") or ""),
            "year": str(raw_meta.get("year") or ""),
            "venue": str(raw_meta.get("venue") or ""),
        }
        merged_extra["curated_reference.json"] = {
            "curated_meta": projected_meta,
            "curated_rows": ref.get("curated_rows") or [],
            "cleaning_warnings": ref.get("cleaning_warnings") or [],
        }
    metadata = {
        "material_id": material["material_id"],
        "domain_code": material["domain_code"],
        "material_type": material["material_type"],
        "title": material.get("title") or "",
        "source_uri": material.get("source_uri") or "",
        "page_images": sorted(f"source/{k}" for k in page_images),
    }

    def _setup(work_dir: Path) -> None:
        build_readonly_sandbox(
            work_dir,
            metadata=metadata,
            fulltext=fulltext,
            pages=pages,
            extra_files=merged_extra or None,
            binary_files=page_images,
        )

    return _setup


_EXPERT_NOTE_NO_DATA_HINTS = (
    "无实测",
    "缺少实测",
    "缺失实测",
    "无定量",
    "缺少定量",
    "图表读数",
    "无样品",
    "缺少样品",
    "samples为空",
    "measurements为空",
)


_STAGED_EXTRACT_STAGE1_ADDENDUM = (
    "\n\n【多阶段 Stage 1 边界约定】\n"
    "1. 同套物理样品的系列表征与性能研究在共享对照与变量设计时优先归入同一 `study_unit`，"
    "避免跨单元重复建档或为中间表征/纯原料新造伪样品，并覆盖正文与图注提及的全部对比样品；\n"
    "2. 本阶段仅提供全文文本而不提供页面图像，后续由 Stage 2 读图补全；"
    "**严禁**在 `limit_text` 或 `abstract_zh` 中声称「无页面图像/未附原图/无法读图」。"
)


def _effective_audit_flags(audit_raw: dict, *, material_type: str = "") -> list[dict]:
    """Filter out known schema-noise and P2_minor flags so targeted repair only acts on real defects."""
    raw_flagged = audit_raw.get("flagged_items") or []
    effective: list[dict] = []
    for item in raw_flagged:
        if not isinstance(item, dict):
            continue
        if str(item.get("severity") or "").strip() == "P2_minor":
            continue
        issue = str(item.get("issue") or "")
        if "source_meta" in issue and "file_name" in issue:
            continue
        if material_type == "expert_note" and any(
            kw in issue.replace(" ", "") for kw in _EXPERT_NOTE_NO_DATA_HINTS
        ):
            continue
        effective.append(item)
    return effective


def _effective_audit_missed(audit_raw: dict, *, material_type: str = "") -> list[dict]:
    """Filter out expert_note no-data noise and P2_minor items from missed_candidates."""
    raw_missed = audit_raw.get("missed_candidates") or []
    effective: list[dict] = []
    for item in raw_missed:
        if not isinstance(item, dict):
            continue
        if str(item.get("severity") or "").strip() == "P2_minor":
            continue
        desc = str(item.get("description") or "")
        if material_type == "expert_note" and any(
            kw in desc.replace(" ", "") for kw in _EXPERT_NOTE_NO_DATA_HINTS
        ):
            continue
        effective.append(item)
    return effective


def _needs_auto_refine(
    audit_raw: dict,
    *,
    round_no: int = 1,
    prev_audit: dict | None = None,
    material_type: str = "",
) -> bool:
    effective_flagged = _effective_audit_flags(audit_raw, material_type=material_type)
    effective_missed = _effective_audit_missed(audit_raw, material_type=material_type)

    prec = float(audit_raw.get("precision_rate") or 0)
    rec = float(audit_raw.get("recall_rate") or 0)

    if material_type == "expert_note" and not effective_flagged and not effective_missed:
        if prec >= 0.92 and rec >= 0.85:
            return False

    if prec < 0.95 or rec < 0.90:
        if round_no == 1:
            return True
        if (
            prev_audit is not None
            and prec <= float(prev_audit.get("precision_rate") or 0)
            and rec <= float(prev_audit.get("recall_rate") or 0)
            and prec >= 0.93
            and rec >= 0.88
        ):
            return False
        return True

    if round_no >= 2:
        return False

    has_hard_fact_issue = any(
        isinstance(item, dict)
        and any(kw in str(item.get("issue") or "") for kw in _HARD_FACT_KEYWORDS)
        for item in effective_flagged
    )
    if has_hard_fact_issue:
        return True
    if rec < 0.92 and len(effective_missed) >= 3:
        return True
    return False


def _ensure_closure(
    draft: dict,
    *,
    sandbox_setup_fn: Callable[..., Callable[[Path], None]],
    extra: dict[str, object],
    settings: dict,
    runner: Callable[..., tuple[dict, dict]],
    provenances: list[dict],
    progress_cb: Callable[[str], None] | None = None,
) -> dict:
    closure_errors = validate_three_layer(draft)
    if not closure_errors:
        return draft
    if progress_cb:
        progress_cb("正在自动补齐与修正数据关联")
    repair_extra = {**extra, "invalid_draft.json": draft}
    error_bullets = "\n".join(f"- {e}" for e in closure_errors)
    repair_tpl = _profile_for(settings, "material_closure_repair")["prompt_template"]
    if "{closure_errors}" in repair_tpl:
        repair_prompt = render_prompt_template(repair_tpl, {"closure_errors": error_bullets})
    else:
        repair_prompt = repair_tpl + "\n\n【闭合校验错误】\n" + error_bullets
    draft, prov_fix = runner(
        repair_prompt,
        THREE_LAYER_SCHEMA,
        sandbox_setup_fn(repair_extra, include_images=False),
        settings,
        stage="material_closure_repair",
    )
    provenances.append(prov_fix)
    closure_errors = validate_three_layer(draft)
    if closure_errors:
        raise AgentExecutionError(
            "CLOSURE_INVALID", "三层结构校验未通过: " + "；".join(closure_errors[:3])
        )
    return draft


def run_material_pipeline(
    material: dict,
    domain_info: dict,
    settings: dict,
    *,
    instruction: str | None = None,
    run_options: dict | None = None,
    runner: Callable[..., tuple[dict, dict]] = invoke_claude_sandbox,
    progress_cb: Callable[[str], None] | None = None,
    provenance_sink: list[dict] | None = None,
) -> tuple[dict, dict, list[dict]]:
    """Extract/revise orthogonal 3-layer asset, audit, and run configurable auto-refine rounds."""
    opts = run_options or {}
    refine_mode = str(opts.get("refine_mode") or "thorough").strip().lower()
    is_fast = refine_mode == "fast"

    provenances = provenance_sink if provenance_sink is not None else []
    if progress_cb:
        progress_cb(
            "正在通读原文并提取关键数据与结论" if not instruction else "正在按修改意见重新提取内容"
        )

    extra: dict[str, object] = {}
    if instruction and material.get("three_layer_draft"):
        extra["current_draft.json"] = material["three_layer_draft"]

    std_metrics = (
        domain_info.get("standard_metrics") or ""
    ).strip() or "按领域通用中文专业指标命名"
    form_slots = (
        domain_info.get("formulation_slots") or ""
    ).strip() or "写明基材、各组分具体化学名/牌号/比例及测试载体"
    domain_rules = (domain_info.get("domain_rules") or "").strip()

    raw_mode = (
        str(opts.get("extract_mode") or settings.get("extract_mode") or DEFAULT_EXTRACT_MODE)
        .strip()
        .lower()
    )
    if raw_mode not in ALLOWED_EXTRACT_MODES:
        raw_mode = DEFAULT_EXTRACT_MODE
    use_staged = (
        raw_mode == "staged"
        and not instruction
        and (not is_fast or str(opts.get("extract_mode") or "").strip().lower() == "staged")
    )
    effective_extract_mode = "staged" if use_staged else "single"

    extract_tpl = _profile_for(settings, "material_extract")["prompt_template"]
    base_prompt = render_prompt_template(
        extract_tpl,
        {
            "domain_name": domain_info["name"],
            "domain_description": domain_info.get("description", ""),
            "focus_hints": domain_info.get("focus_hints", ""),
            "standard_metrics": std_metrics,
            "formulation_slots": form_slots,
            "material_type": material["material_type"],
            "domain_rules": domain_rules,
        },
    )
    if (
        "{standard_metrics}" not in extract_tpl
        and "{formulation_slots}" not in extract_tpl
        and (domain_info.get("standard_metrics") or domain_info.get("formulation_slots"))
    ):
        base_prompt += (
            "\n\n【领域标准指标与配方要素约束】\n"
            f"- 推荐标准指标与单位：{std_metrics}\n"
            f"- 样品配方必填要素：{form_slots}"
        )
    base_prompt = _append_domain_rules_if_missing(base_prompt, extract_tpl, domain_rules)
    authority_ref = (domain_info.get("authority_ref") or "").strip()
    if authority_ref:
        base_prompt += f"\n\n【领域权威参考标准】\n{authority_ref}"

    ref_payload = (
        material.get("reference_payload")
        if isinstance(material.get("reference_payload"), dict)
        else {}
    )
    has_curated_ref = bool(ref_payload.get("curated_rows"))
    if has_curated_ref:
        base_prompt += (
            "\n\n【双源融合抽取要求（PDF/SI 原文 + 离线人工参考表：取精华去糟粕）】\n"
            "1. 沙盒中已提供 `source/curated_reference.json`（含离线人工整理表的 `curated_meta`、`curated_rows` 及预检 `cleaning_warnings`），请取其精华作为对齐清单：对齐 Excel 中的**配方配比、厚度、多温热收缩、电芯配置（正负极/电解液）**，并把电芯配置独立抽取到 `test_systems[]`；\n"
            "2. **原文唯一真值原则（去糟粕）**：原始 PDF 正文、附带 SI 补充材料页（`source/pages/page-*.md`）及页面图像（三位零填充路径如 `source/page_images/page-001.png`，完整列表见 `source/metadata.json` 的 `page_images` 字段）是唯一事实真值。对照 PDF 与 `cleaning_warnings` 主动剔除 Excel 中的**下拉自增脏串（如 `6mol%`→`7mol%`、`Al2O4`/`Al2O5`）、时间序列小数误解析、单位/量级异常**，以及**涂层/复合膜 `measurement_object` 归属歧义与热收缩 `measurement_basis`（MD/TD/area_based 与保温时长）缺失**，一律以 PDF 原文为准进行修正与补全；\n"
            "3. 必须补全离线表格缺失的完整 L2 `findings` 科学结论与机理解释（含 `claim_type`、`applicable_scope`、`confounder_note` 及 `measurement_ids` 绑定），并为每条实测与结论绑定真实的原文页码 `locators`。"
        )
    is_expert_note = material.get("material_type") == "expert_note"
    if is_expert_note:
        base_prompt += (
            "\n\n【专家笔记/机理经验专属约束（expert_note）】\n"
            "1. 当前素材为专家笔记/定性机理经验文档，可能不包含真实实验样品或定量实测数据。\n"
            "2. **零伪造硬约束**：当原文无真实实验样品与定量实测数值时，**允许且要求** `study_units[].samples = []`、`measurements = []`；**严禁**将机理概念、抽象作用体制或讨论场景伪造成样品（如虚构“延迟型促进体系”“过量增塑剂体系”等伪样品），严禁虚构任何定量数值。\n"
            '3. **章节化机理抽取**：按原文标题层级（`###` / `####` 等）组织 `study_units`，将每条因果机理链、添加剂交互规则、表格诊断逻辑与非单调/边界警示准确抽取为 `findings[]`，并统一标记 `evidence_basis = "mechanistic_prior"`、`measurement_ids = []`。\n'
            "4. **章节溯源**：在 `locators[]` 中优先填写清晰的原文完整章节标题到 `section` 字段，保留忠实原文的 `quote` 引句。"
        )
    extract_prompt = base_prompt
    if instruction:
        extract_prompt += (
            "\n\n【人工修订要求】请先读取 `source/current_draft.json`，保留未受影响且正确的结构，严格按以下人工意见进行修订：\n"
            + instruction.strip()
        )

    raw_render_opt = opts.get("render_images")
    if raw_render_opt is None:
        render_images = not is_expert_note
    elif isinstance(raw_render_opt, str):
        render_images = raw_render_opt.strip().lower() not in ("0", "false", "no", "off")
    else:
        render_images = bool(raw_render_opt)

    precomputed = _precompute_material_sources(material, render_images=render_images)

    def _mk_setup(
        x: dict[str, object] | None, *, include_images: bool = True
    ) -> Callable[[Path], None]:
        return _material_sandbox_setup(
            material,
            x,
            render_images=render_images,
            precomputed=precomputed,
            include_images=include_images,
        )

    mat_type = str(material.get("material_type") or "")
    if use_staged:
        stage1_prompt = extract_prompt + _STAGED_EXTRACT_STAGE1_ADDENDUM
        draft, prov1 = runner(
            stage1_prompt,
            THREE_LAYER_SCHEMA,
            _mk_setup(extra, include_images=False),
            settings,
            stage="material_extract",
        )
        provenances.append(prov1)
        draft = _ensure_closure(
            draft,
            sandbox_setup_fn=_mk_setup,
            extra=extra,
            settings=settings,
            runner=runner,
            provenances=provenances,
            progress_cb=progress_cb,
        )
        sanitize_three_layer_metrics(draft)

        if precomputed[2] and not is_expert_note:
            if progress_cb:
                progress_cb("正在解析图表页中的定量曲线与定性表征")
            chart_tpl = _profile_for(settings, "material_chart_extract")["prompt_template"]
            chart_prompt = render_prompt_template(
                chart_tpl,
                {
                    "domain_name": domain_info["name"],
                    "standard_metrics": std_metrics,
                    "formulation_slots": form_slots,
                    "domain_rules": domain_rules,
                },
            )
            chart_prompt = _append_domain_rules_if_missing(chart_prompt, chart_tpl, domain_rules)
            if authority_ref:
                chart_prompt += f"\n\n【领域权威参考标准】\n{authority_ref}"
            if has_curated_ref:
                chart_prompt += "\n\n【双源核对】请结合 `source/curated_reference.json` 与页面图像补全缺失的曲线读数与表征观察，以 PDF 原文图像为准。"
            chart_patch, prov_chart = runner(
                chart_prompt,
                CHART_EXTRACT_PATCH_SCHEMA,
                _mk_setup({**extra, "base_draft.json": draft}, include_images=True),
                settings,
                stage="material_chart_extract",
            )
            provenances.append(prov_chart)
            chart_errs = validate_chart_patch(chart_patch)
            if chart_errs:
                raise AgentExecutionError(
                    "CHART_PATCH_INVALID", "图表补丁格式无效: " + "；".join(chart_errs[:3])
                )
            draft = merge_chart_patch(draft, chart_patch)

        if progress_cb:
            progress_cb("正在整合研究单元证据画像与精简科学洞察")
        synth_tpl = _profile_for(settings, "material_insight_synth")["prompt_template"]
        synth_prompt = render_prompt_template(
            synth_tpl,
            {
                "domain_name": domain_info["name"],
                "domain_description": domain_info.get("description", ""),
                "focus_hints": domain_info.get("focus_hints", ""),
                "standard_metrics": std_metrics,
                "formulation_slots": form_slots,
                "domain_rules": domain_rules,
            },
        )
        synth_prompt = _append_domain_rules_if_missing(synth_prompt, synth_tpl, domain_rules)
        if authority_ref:
            synth_prompt += f"\n\n【领域权威参考标准】\n{authority_ref}"
        if is_expert_note:
            synth_prompt += "\n\n【专家笔记约束】`findings[].evidence_basis` 统一标记为 `mechanistic_prior`，`measurement_ids=[]`。"
        synth_patch, prov_synth = runner(
            synth_prompt,
            INSIGHT_SYNTH_PATCH_SCHEMA,
            _mk_setup({**extra, "merged_draft.json": draft}, include_images=False),
            settings,
            stage="material_insight_synth",
        )
        provenances.append(prov_synth)
        synth_errs = validate_insight_patch(synth_patch)
        if synth_errs:
            raise AgentExecutionError(
                "INSIGHT_PATCH_INVALID", "洞察补丁格式无效: " + "；".join(synth_errs[:3])
            )
        draft = merge_insight_patch(draft, synth_patch)
    else:
        draft, prov1 = runner(
            extract_prompt,
            THREE_LAYER_SCHEMA,
            _mk_setup(extra),
            settings,
            stage="material_extract",
        )
        provenances.append(prov1)
    draft = _ensure_closure(
        draft,
        sandbox_setup_fn=_mk_setup,
        extra=extra,
        settings=settings,
        runner=runner,
        provenances=provenances,
        progress_cb=progress_cb,
    )
    sanitize_three_layer_metrics(draft)

    step_a_diag = diagnose_step_a_quality(draft, material_type=mat_type)
    if step_a_diag.get("blocking"):
        if progress_cb:
            progress_cb("正在自动修正确定性语义硬矛盾")
        blocking_bullets = "\n".join(f"- {e}" for e in step_a_diag["blocking"])
        repair_extra = {**extra, "invalid_draft.json": draft}
        repair_tpl = _profile_for(settings, "material_closure_repair")["prompt_template"]
        if "{closure_errors}" in repair_tpl:
            repair_prompt = render_prompt_template(repair_tpl, {"closure_errors": blocking_bullets})
        else:
            repair_prompt = repair_tpl + "\n\n【语义硬矛盾修正】\n" + blocking_bullets
        draft, prov_sem = runner(
            repair_prompt,
            THREE_LAYER_SCHEMA,
            _mk_setup(repair_extra, include_images=False),
            settings,
            stage="material_closure_repair",
        )
        provenances.append(prov_sem)
        draft = _ensure_closure(
            draft,
            sandbox_setup_fn=_mk_setup,
            extra=extra,
            settings=settings,
            runner=runner,
            provenances=provenances,
            progress_cb=progress_cb,
        )
        sanitize_three_layer_metrics(draft)

    if progress_cb:
        progress_cb("正在对照原文逐条核对准确率与内容覆盖率")

    audit_tpl = _profile_for(settings, "material_audit")["prompt_template"]
    audit_prompt = render_prompt_template(
        audit_tpl,
        {
            "domain_name": domain_info["name"],
            "standard_metrics": std_metrics,
            "formulation_slots": form_slots,
            "domain_rules": domain_rules,
        },
    )
    if (
        "{standard_metrics}" not in audit_tpl
        and "{formulation_slots}" not in audit_tpl
        and (domain_info.get("standard_metrics") or domain_info.get("formulation_slots"))
    ):
        audit_prompt += (
            "\n\n【领域标准指标与配方要素约束】\n"
            f"- 推荐标准指标与单位：{std_metrics}\n"
            f"- 样品配方必填要素：{form_slots}"
        )
    audit_prompt = _append_domain_rules_if_missing(audit_prompt, audit_tpl, domain_rules)
    if authority_ref:
        audit_prompt += f"\n\n【领域权威参考标准】\n{authority_ref}"
    if has_curated_ref:
        audit_prompt += (
            "\n\n【双源融合核验要求】请同时对照 `source/curated_reference.json`，核查 `source_meta` 是否完整、"
            "是否已吸收参考表中的配方/厚度/多温收缩/电芯配置精华并正确映射到 `test_systems[]`，同时核查是否已对照 PDF 剔除 `cleaning_warnings` 提示的下拉自增/小数误解析脏串、以及涂层/复合膜 `measurement_object` 归属歧义与热收缩 `measurement_basis` 缺失（若参考表自身存在清洗告警或与 PDF 冲突，仍以 PDF 原文为准）。"
            "注意：`source_meta` 仅包含 `original_title`、`doi`、`year`、`venue` 四个固定字段（Schema 禁止写入 `file_name`，严禁将缺少 `file_name` 列为问题）。"
        )
    if is_expert_note:
        audit_prompt += (
            "\n\n【专家笔记/机理经验专属核对约束（expert_note）】\n"
            "1. 当前素材为定性专家笔记/机理经验文档，原文无真实实验样品或定量实测属正常现象；**严禁因 `samples=[]`、`measurements=[]`、无定量实验数据或无图表读数而扣减 `recall_rate`、列出 `missed_candidates` 或触发无效返工**。\n"
            "2. 重点核查：① 草稿是否在无实测原文中伪造了概念样品或虚构数值（若有则必须写入 `flagged_items` 要求清空）；② 原文各章节的机理因果链、表格规则与边界/非单调警示是否完整覆盖；③ `findings[].evidence_basis` 是否正确标注为 `mechanistic_prior`；④ `locators` 章节与引句是否忠实原文。"
        )
    audit_raw, prov2 = runner(
        audit_prompt,
        AUDIT_REPORT_SCHEMA,
        _mk_setup({"extracted_draft.json": draft}),
        settings,
        stage="material_audit",
    )
    provenances.append(prov2)
    audit_errors = validate_audit_report(audit_raw)
    if audit_errors:
        raise AgentExecutionError(
            "AUDIT_INVALID", "核验报告格式无效: " + "；".join(audit_errors[:3])
        )

    raw_rounds = settings.get("auto_refine_rounds")
    max_refine_rounds = (
        0
        if is_fast
        else (
            DEFAULT_AUTO_REFINE_ROUNDS
            if raw_rounds is None
            else max(MIN_AUTO_REFINE_ROUNDS, min(MAX_AUTO_REFINE_ROUNDS, int(raw_rounds)))
        )
    )
    auto_refined_rounds = 0
    fast_flag_repaired = False

    if is_fast:
        effective_flags = _effective_audit_flags(audit_raw, material_type=mat_type)
        effective_missed = _effective_audit_missed(audit_raw, material_type=mat_type)
        if effective_flags or effective_missed:
            if progress_cb:
                progress_cb(
                    f"正在针对核对检出的 {len(effective_flags)} 项存疑与 {len(effective_missed)} 项关键遗漏执行定点修复"
                )
            flag_extra: dict[str, object] = {
                "current_draft.json": draft,
                "flagged_items.json": effective_flags,
                "missed_candidates.json": effective_missed,
            }
            flag_prompt = (
                "你是 MaterialBrain（MB）材料科学定点修订专家（领域："
                f"{domain_info['name']}）。\n"
                f"领域推荐标准指标与单位：{std_metrics}\n"
                f"领域样品配方与体系要素：{form_slots}\n"
                f"领域专属约束：{domain_rules}\n"
                "【核对存疑与关键遗漏低成本增量补丁修复（Fast Mode）】请先读取 `source/current_draft.json`、`source/flagged_items.json` 与 `source/missed_candidates.json`，**仅输出最小化的增量补丁 JSON（`FAST_REPAIR_PATCH_SCHEMA`），严禁重写整篇草稿**：\n"
                "1. 针对 `source/flagged_items.json` 列出的存疑/错位/幻觉项：需更新既有记录时，在 `upsert_measurements` / `upsert_observations` / `upsert_findings` / `upsert_locators` / `upsert_test_systems` 中使用原 ID 覆盖，或在 `sample_updates` 中按 `(unit_id, sample_id)` 局部更新样品字段（若目标 `unit_id` 缺失对比样品，可在 `sample_updates` 中提供非空 `name` 新增），或在 `study_unit_updates` 中修正 `limit_text`/`confounders`/`missing_params`；需删除错误幻觉项时，将其 ID 写入 `remove_measurement_ids` / `remove_observation_ids` / `remove_finding_ids`（若删除了某条实验结论的全部支撑实测，请同步在 `upsert_findings` 或 `remove_finding_ids` 中更新或删除该结论，避免悬空）；\n"
                "2. 针对 `source/missed_candidates.json` 列出的关键遗漏项：在 `source/fulltext.md` 定位对应 `page` 页码后，按需读取 `missed_candidates` 指向页码的关键图表 PNG（`source/page_images/page-00X.png`，严禁打开封面或纯文字页 PNG），仅将新增的测试体系/测量/观察/结论/定位写入对应 `upsert_*` 数组，并严格绑定 `current_draft.json` 中已存在（或本次 `sample_updates` 新增）的 `unit_id` 与 `sample_id`；\n"
                "3. 未被提及的样品、测量、结论与定位会自动完整保留，不需要重复输出；未使用的数组输出 `[]`；\n"
                "4. 确保 `metric` 不带单位括号、所有 `locator_ids` 均存在于 `current_draft.json` 或本次 `upsert_locators` 中，输出合法紧凑的 `FAST_REPAIR_PATCH_SCHEMA` JSON。"
            )
            if authority_ref:
                flag_prompt += f"\n\n【领域权威参考标准】\n{authority_ref}"
            if has_curated_ref:
                flag_prompt += "\n\n【双源核对】请结合 `source/curated_reference.json` 与 PDF 原文修正存疑项并补全关键遗漏，仍以 PDF 原文为唯一真值。"
            if is_expert_note:
                flag_prompt += "\n\n【专家笔记约束】严禁伪造实验样品或定量数值；`findings[].evidence_basis` 统一标记为 `mechanistic_prior`，`measurement_ids=[]`。"
            patch_settings = _settings_with_effort_cap(settings, "material_extract", "low")
            fast_patch, prov_flag = runner(
                flag_prompt,
                FAST_REPAIR_PATCH_SCHEMA,
                _mk_setup(flag_extra),
                patch_settings,
                stage="material_extract",
            )
            provenances.append(prov_flag)
            patch_errs = validate_fast_repair_patch(fast_patch)
            if patch_errs:
                raise AgentExecutionError(
                    "FAST_REPAIR_PATCH_INVALID",
                    "定点修复补丁格式无效: " + "；".join(patch_errs[:3]),
                )
            draft = merge_fast_repair_patch(draft, fast_patch)
            draft = _ensure_closure(
                draft,
                sandbox_setup_fn=_mk_setup,
                extra=flag_extra,
                settings=settings,
                runner=runner,
                provenances=provenances,
                progress_cb=progress_cb,
            )
            sanitize_three_layer_metrics(draft)
            auto_refined_rounds = 1
            fast_flag_repaired = True

    prev_audit: dict | None = None
    for round_no in range(1, max_refine_rounds + 1):
        if not _needs_auto_refine(
            audit_raw,
            round_no=round_no,
            prev_audit=prev_audit,
            material_type=mat_type,
        ):
            break
        if progress_cb:
            progress_cb(f"正在根据核对报告自主修复与补抽（第 {round_no}/{max_refine_rounds} 轮）")
        refine_extra: dict[str, object] = {
            "current_draft.json": draft,
            "last_audit_report.json": audit_raw,
        }
        refine_prompt = (
            base_prompt
            + "\n\n【核对驱动自主修复（第 "
            + str(round_no)
            + " 轮）】请先读取 `source/current_draft.json` 与 `source/last_audit_report.json`：\n"
            "1. 逐条修正 `flagged_items` 指出的归属、条件、配方比例、样品清单或页码锚点问题（严禁保留原文未说明的条件或外部评价温区）；\n"
            '2. **按需精准读图（严禁逐页全读 PNG）**：`source/fulltext.md` 已包含按 `## Page N` 组织的完整全文，无需逐个读取 `source/pages/page-*.md`；请先在 `source/fulltext.md` 定位 `missed_candidates` 对应的具体页码，**仅对那 1–3 个关键图表页调用 `Read` 查看三位零填充页面图像（如 `source/page_images/page-001.png`，完整清单见 `source/metadata.json`）**，严禁打开封面、纯文字或参考文献页 PNG，补抽遗漏的实验数据、对比曲线图终点/代表点读数（在 `conditions` 注明 `（图表读数估算，约值）` 并标记 `data_origin="plot_estimated"`）与关键机理解释；\n'
            "3. 保留已正确的结构及已与曲线图吻合的图表估算记录，输出完整合法的修正后 JSON。"
        )
        draft, prov_ref = runner(
            refine_prompt,
            THREE_LAYER_SCHEMA,
            _mk_setup(refine_extra),
            settings,
            stage="material_extract",
        )
        provenances.append(prov_ref)
        draft = _ensure_closure(
            draft,
            sandbox_setup_fn=_mk_setup,
            extra=refine_extra,
            settings=settings,
            runner=runner,
            provenances=provenances,
            progress_cb=progress_cb,
        )
        sanitize_three_layer_metrics(draft)
        auto_refined_rounds += 1

        if progress_cb:
            progress_cb(f"正在复核第 {round_no} 轮自主修复结果")
        prev_audit = audit_raw
        audit_raw, prov_re = runner(
            audit_prompt,
            AUDIT_REPORT_SCHEMA,
            _mk_setup({"extracted_draft.json": draft}),
            settings,
            stage="material_audit",
        )
        provenances.append(prov_re)
        audit_errors = validate_audit_report(audit_raw)
        if audit_errors:
            raise AgentExecutionError(
                "AUDIT_INVALID", "核验报告格式无效: " + "；".join(audit_errors[:3])
            )

    sanitize_three_layer_metrics(draft)
    final_step_a_diag = diagnose_step_a_quality(draft, material_type=mat_type)
    audit_report = {
        "schema_valid": True,
        "closure_errors": [],
        "extract_mode": effective_extract_mode,
        "auto_refined_rounds": auto_refined_rounds,
        **({"fast_flag_repaired": True} if fast_flag_repaired else {}),
        "step_a_diagnostics": {
            "warnings": final_step_a_diag.get("warnings", []),
            "blocking": final_step_a_diag.get("blocking", []),
            "stats": final_step_a_diag.get("stats", {}),
        },
        **audit_raw,
    }
    return draft, audit_report, provenances


def run_rd_plan_pipeline(
    task: dict,
    domain_info: dict,
    domain_materials: list[dict],
    settings: dict,
    *,
    reference_domains: list[dict] | None = None,
    instruction: str | None = None,
    runner: Callable[..., tuple[dict, dict]] = invoke_claude_sandbox,
    progress_cb: Callable[[str], None] | None = None,
    provenance_sink: list[dict] | None = None,
) -> tuple[dict, list[dict]]:
    """Design or revise an experimental R&D plan and auto-generate generated_title from goal_input."""
    provenances = provenance_sink if provenance_sink is not None else []
    ref_domains = [
        d
        for d in (reference_domains or [])
        if isinstance(d, dict) and d.get("domain_code") != domain_info.get("domain_code")
    ]
    if progress_cb:
        progress_cb(
            (
                "正在参考主领域及跨领域资料拟定任务标题与实验方案"
                if ref_domains
                else "正在参考同领域资料拟定任务标题与实验方案"
            )
            if not instruction
            else "正在按修改意见重新生成实验方案"
        )

    primary_code = str(domain_info.get("domain_code") or task.get("domain_code") or "").strip()
    primary_name = str(domain_info.get("name") or primary_code)
    ref_name_map = {
        str(d.get("domain_code") or ""): str(d.get("name") or d.get("domain_code") or "")
        for d in ref_domains
    }

    # Strictly deduplicate materials by material_id (preferring is_primary_domain=True if duplicated).
    dedup_by_mid: dict[str, dict] = {}
    for m in domain_materials:
        mid = str(m.get("material_id") or "").strip()
        if not mid:
            continue
        m_code = str(m.get("domain_code") or primary_code).strip()
        m_name = str(
            m.get("domain_name")
            or (primary_name if m_code == primary_code else ref_name_map.get(m_code, m_code))
        )
        m_codes = list(m.get("domain_codes") or [m_code])
        m_names = list(m.get("domain_names") or [m_name])
        is_primary = (
            bool(m["is_primary_domain"])
            if "is_primary_domain" in m
            else (primary_code in m_codes or m_code == primary_code)
        )
        item = {
            "material_id": mid,
            "title": m["title"],
            "material_type": m["material_type"],
            "domain_code": m_code,
            "domain_name": m_name,
            "domain_codes": m_codes,
            "domain_names": m_names,
            "is_primary_domain": is_primary,
            "three_layer": m.get("three_layer_draft"),
        }
        prev = dedup_by_mid.get(mid)
        if prev is None or (item["is_primary_domain"] and not prev["is_primary_domain"]):
            dedup_by_mid[mid] = item

    knowledge_pack = list(dedup_by_mid.values())

    def _tsv_cell(value: object) -> str:
        return " ".join(str(value or "").replace("\t", " ").splitlines()).strip()

    def _compact_material_card(item: dict) -> dict:
        tl = item.get("three_layer") or {}
        compact_units = []
        for u in tl.get("study_units") or []:
            compact_units.append(
                {
                    "unit_id": u.get("unit_id", ""),
                    "question": u.get("question", ""),
                    "design": u.get("design", ""),
                    "summary": u.get("summary", ""),
                    "limit_text": u.get("limit_text", ""),
                    **({"confounders": u["confounders"]} if u.get("confounders") else {}),
                    **({"missing_params": u["missing_params"]} if u.get("missing_params") else {}),
                    **(
                        {"evidence_profile": u["evidence_profile"]}
                        if u.get("evidence_profile")
                        else {}
                    ),
                    "samples": [
                        {
                            "sample_id": s.get("sample_id", ""),
                            "name": s.get("name", ""),
                            "role": humanize_role(str(s.get("role", ""))),
                            "composition": s.get("composition", ""),
                            **(
                                {"process_route": s["process_route"]}
                                if s.get("process_route")
                                else {}
                            ),
                            **(
                                {"material_family": s["material_family"]}
                                if s.get("material_family")
                                else {}
                            ),
                            **({"sample_type": s["sample_type"]} if s.get("sample_type") else {}),
                            **({"ingredients": s["ingredients"]} if s.get("ingredients") else {}),
                            **(
                                {"process_params": s["process_params"]}
                                if s.get("process_params")
                                else {}
                            ),
                        }
                        for s in (u.get("samples") or [])
                    ],
                }
            )
        compact_meas = [
            {
                "measurement_id": m.get("measurement_id", ""),
                "unit_id": m.get("unit_id", ""),
                "sample_id": m.get("sample_id", ""),
                "metric": humanize_metric(str(m.get("metric", ""))),
                "value_text": m.get("value_text", ""),
                **({"value_num": m["value_num"]} if m.get("value_num") is not None else {}),
                **({"is_approx": bool(m["is_approx"])} if m.get("is_approx") is not None else {}),
                **({"uncertainty": m["uncertainty"]} if m.get("uncertainty") else {}),
                **({"replicates": m["replicates"]} if m.get("replicates") else {}),
                "unit": m.get("unit", ""),
                "baseline_delta": m.get("baseline_delta", ""),
                "conditions": humanize_conditions(str(m.get("conditions", ""))),
                "data_origin": infer_data_origin(m),
                **(
                    {"measurement_object": m["measurement_object"]}
                    if m.get("measurement_object")
                    else {}
                ),
                **(
                    {"measurement_basis": m["measurement_basis"]}
                    if m.get("measurement_basis")
                    else {}
                ),
                **({"test_system_id": m["test_system_id"]} if m.get("test_system_id") else {}),
                "locator_ids": m.get("locator_ids", []),
            }
            for m in (tl.get("measurements") or [])
        ]
        compact_findings = [
            {
                "finding_id": f.get("finding_id", ""),
                "unit_id": f.get("unit_id", ""),
                "relation_to_l1": f.get("relation_to_l1", ""),
                "statement": f.get("statement", ""),
                "conditions": f.get("conditions", ""),
                "assessment": f.get("assessment", ""),
                "assessment_rationale": f.get("assessment_rationale", ""),
                "evidence_basis": infer_evidence_basis(
                    f, material_type=str(item.get("material_type") or "")
                ),
                **({"claim_type": f["claim_type"]} if f.get("claim_type") else {}),
                **(
                    {"applicable_scope": f["applicable_scope"]} if f.get("applicable_scope") else {}
                ),
                **({"confounder_note": f["confounder_note"]} if f.get("confounder_note") else {}),
                "measurement_ids": f.get("measurement_ids", []),
                "observation_ids": f.get("observation_ids", []),
                **(
                    {"evidence_quality": f["evidence_quality"]} if f.get("evidence_quality") else {}
                ),
                "locator_ids": f.get("locator_ids", []),
            }
            for f in (tl.get("findings") or [])
        ]
        # Keep only page/section index for locators; strip long verbatim quotes to save tokens.
        compact_locators = [
            {
                "locator_id": loc.get("locator_id", ""),
                "page": loc.get("page", 1),
                "section": loc.get("section", ""),
            }
            for loc in (tl.get("locators") or [])
        ]
        return {
            "material_id": item["material_id"],
            "title": item["title"],
            "material_type": item["material_type"],
            "domain_code": item["domain_code"],
            "domain_name": item["domain_name"],
            "domain_codes": item["domain_codes"],
            "domain_names": item["domain_names"],
            "is_primary_domain": item["is_primary_domain"],
            "abstract_zh": tl.get("abstract_zh", ""),
            "test_systems": tl.get("test_systems") or [],
            "study_units": compact_units,
            "measurements": compact_meas,
            "observations": tl.get("observations") or [],
            "findings": compact_findings,
            "locators": compact_locators,
        }

    def _setup(work_dir: Path) -> None:
        metric_counts: Counter[str] = Counter()
        for item in knowledge_pack:
            tl = item.get("three_layer") or {}
            for m in tl.get("measurements") or []:
                m_name = humanize_metric(str(m.get("metric", "")).strip())
                if m_name:
                    metric_counts[m_name] += 1

        primary_items = [it for it in knowledge_pack if it["is_primary_domain"]]
        cross_items = [it for it in knowledge_pack if not it["is_primary_domain"]]

        catalog_lines = [
            f"# 主领域「{domain_info['name']}」（{primary_code}）L0 素材目录（共 {len(knowledge_pack)} 份已确认素材：主领域 {len(primary_items)} 份 / 跨领域参考 {len(cross_items)} 份）",
            "",
        ]
        if ref_domains:
            catalog_lines.append("## 跨领域参考知识库范围")
            for rd in ref_domains:
                desc = (rd.get("description") or "").strip()
                catalog_lines.append(
                    f"- `{rd['domain_code']}` {rd['name']}" + (f"：{desc}" if desc else "")
                )
            catalog_lines.append("")

        catalog_lines.extend(
            [
                "## 高频定量指标分布",
                ", ".join(f"{name} ({cnt})" for name, cnt in metric_counts.most_common(15))
                or "暂无",
                "",
                "（请用 Grep 检索 `measurements.tsv` / `observations.tsv` / `findings.tsv`（均含 `domain_code` 列；`findings.tsv` 另含 `evidence_basis` 证据性质列），按需 Read `materials/<id>.json`）",
                "",
            ]
        )
        meas_rows = [
            "material_id\tdomain_code\tmeasurement_id\tmetric\tvalue_unit\tbaseline_delta\tsample\tprocess_route\tmaterial_family\tconditions\tdata_origin\tmeasurement_object\tmeasurement_basis\ttest_system_id\tis_approx\tuncertainty\treplicates"
        ]
        obs_rows = [
            "material_id\tdomain_code\tobservation_id\tmethod\tobservation_object\tsamples\tsummary\tconditions"
        ]
        find_rows = [
            "material_id\tdomain_code\tfinding_id\trelation\tassessment\tevidence_basis\tstatement\tconditions\tclaim_type\tapplicable_scope\tconfounder_note"
        ]

        extra: dict[str, object] = {}
        primary_catalog_entries: list[str] = []
        cross_catalog_entries: list[str] = []

        for item in knowledge_pack:
            mid = item["material_id"]
            card = _compact_material_card(item)
            extra[f"materials/{mid}.json"] = card

            sample_map = {
                s["sample_id"]: (
                    f"{s['name']} ({s['role']})",
                    str(s.get("process_route") or ""),
                    str(s.get("material_family") or ""),
                )
                for u in card["study_units"]
                for s in u["samples"]
                if s.get("sample_id")
            }
            metrics_in_doc = list(
                dict.fromkeys(m["metric"] for m in card["measurements"] if m["metric"])
            )
            summary_one = _tsv_cell(card["abstract_zh"])[:120]
            domains_label = "、".join(item["domain_names"])
            line = (
                f"- [{mid}] [{item['domain_code']}:{domains_label}] 《{item['title']}》（{item['material_type']}）：{summary_one} | "
                f"指标：{', '.join(metrics_in_doc[:8]) or '无'} | {len(card['measurements'])} 条实测 / {len(card['findings'])} 条结论"
            )
            if item["is_primary_domain"]:
                primary_catalog_entries.append(line)
            else:
                cross_catalog_entries.append(line)

            for m in card["measurements"]:
                val_unit = f"{m['value_text']} {m['unit']}".strip()
                sname, sroute, sfamily = sample_map.get(m["sample_id"], (m["sample_id"], "", ""))
                meas_rows.append(
                    "\t".join(
                        [
                            _tsv_cell(mid),
                            _tsv_cell(item["domain_code"]),
                            _tsv_cell(m["measurement_id"]),
                            _tsv_cell(m["metric"]),
                            _tsv_cell(val_unit),
                            _tsv_cell(m["baseline_delta"]),
                            _tsv_cell(sname),
                            _tsv_cell(sroute),
                            _tsv_cell(sfamily),
                            _tsv_cell(m["conditions"]),
                            _tsv_cell(m.get("data_origin", "table_measured")),
                            _tsv_cell(m.get("measurement_object", "")),
                            _tsv_cell(m.get("measurement_basis", "")),
                            _tsv_cell(m.get("test_system_id", "")),
                            _tsv_cell(
                                "true"
                                if m.get("is_approx") is True
                                else ("false" if m.get("is_approx") is False else "")
                            ),
                            _tsv_cell(m.get("uncertainty", "")),
                            _tsv_cell(m.get("replicates", "")),
                        ]
                    )
                )
            for obs in card["observations"]:
                obs_samples = ", ".join(
                    sample_map.get(sid, (sid,))[0] for sid in (obs.get("sample_ids") or [])
                )
                obs_rows.append(
                    "\t".join(
                        [
                            _tsv_cell(mid),
                            _tsv_cell(item["domain_code"]),
                            _tsv_cell(obs.get("observation_id", "")),
                            _tsv_cell(obs.get("method", "")),
                            _tsv_cell(obs.get("observation_object", "")),
                            _tsv_cell(obs_samples),
                            _tsv_cell(obs.get("summary", "")),
                            _tsv_cell(obs.get("conditions", "")),
                        ]
                    )
                )
            for f in card["findings"]:
                find_rows.append(
                    "\t".join(
                        [
                            _tsv_cell(mid),
                            _tsv_cell(item["domain_code"]),
                            _tsv_cell(f["finding_id"]),
                            _tsv_cell(f["relation_to_l1"]),
                            _tsv_cell(f["assessment"]),
                            _tsv_cell(f["evidence_basis"]),
                            _tsv_cell(f["statement"]),
                            _tsv_cell(f["conditions"]),
                            _tsv_cell(f.get("claim_type", "")),
                            _tsv_cell(f.get("applicable_scope", "")),
                            _tsv_cell(f.get("confounder_note", "")),
                        ]
                    )
                )

        catalog_lines.append(
            f"## 主领域素材（{domain_info['name']} [{primary_code}]，共 {len(primary_catalog_entries)} 份）"
        )
        catalog_lines.extend(primary_catalog_entries or ["- 暂无主领域已确认素材"])
        catalog_lines.append("")
        if ref_domains or cross_catalog_entries:
            catalog_lines.append(
                f"## 跨领域参考素材（共 {len(cross_catalog_entries)} 份，仅供配方/机理借鉴，验收标准须严格对齐主领域）"
            )
            catalog_lines.extend(cross_catalog_entries or ["- 所选参考领域暂无已确认素材"])
            catalog_lines.append("")

        from . import modeling

        extra["00_catalog.md"] = "\n".join(catalog_lines)
        extra["model_insights.md"] = modeling.render_model_insights_markdown(
            primary_items,
            domain_code=primary_code,
            domain_name=primary_name,
        )
        extra["measurements.tsv"] = "\n".join(meas_rows)
        extra["observations.tsv"] = "\n".join(obs_rows)
        extra["findings.tsv"] = "\n".join(find_rows)
        if instruction and task.get("plan_draft"):
            extra["current_plan.json"] = task["plan_draft"]
        build_readonly_sandbox(
            work_dir,
            metadata={
                "task_id": task["task_id"],
                "domain_code": task["domain_code"],
                "reference_domains": [rd["domain_code"] for rd in ref_domains],
            },
            fulltext=f"# 研发目标\n\n{task['goal_input']}\n",
            extra_files=extra,
        )

    std_metrics = (
        domain_info.get("standard_metrics") or ""
    ).strip() or "按领域通用中文专业指标命名"
    form_slots = (
        domain_info.get("formulation_slots") or ""
    ).strip() or "写明基材、各组分具体化学名/牌号/比例及测试载体"
    domain_rules = (domain_info.get("domain_rules") or "").strip()

    plan_tpl = _profile_for(settings, "rd_plan")["prompt_template"]
    prompt = render_prompt_template(
        plan_tpl,
        {
            "domain_name": domain_info["name"],
            "domain_description": domain_info.get("description", ""),
            "focus_hints": domain_info.get("focus_hints", ""),
            "standard_metrics": std_metrics,
            "formulation_slots": form_slots,
            "domain_rules": domain_rules,
        },
    )
    if (
        "{standard_metrics}" not in plan_tpl
        and "{formulation_slots}" not in plan_tpl
        and (domain_info.get("standard_metrics") or domain_info.get("formulation_slots"))
    ):
        prompt += (
            "\n\n【领域标准指标与配方要素约束】\n"
            f"- 推荐标准指标与单位：{std_metrics}\n"
            f"- 样品配方必填要素：{form_slots}"
        )
    prompt = _append_domain_rules_if_missing(prompt, plan_tpl, domain_rules)
    if "evidence_basis" not in plan_tpl:
        prompt += (
            "\n\n【证据性质区分约束（evidence_basis）】\n"
            "- `source/findings.tsv` 含 `evidence_basis` 证据性质列（`experimental` 实测支撑 / `mechanistic_prior` 机理经验先验 / `literature_review` 文献综述归纳）。\n"
            "- 引用 `mechanistic_prior` 机理先验作为方案假设依据时，须注明待本轮实验验证，严禁与实测基线数据混淆。"
        )
    if ref_domains or any(not it["is_primary_domain"] for it in knowledge_pack):
        ref_summary = "、".join(f"{rd['name']}（{rd['domain_code']}）" for rd in ref_domains)
        prompt += (
            "\n\n【跨领域参考知识库与迁移边界约束】\n"
            f"- 本次任务除主领域「{domain_info['name']}（{primary_code}）」外，额外开放了跨领域参考知识库"
            + (f"：{ref_summary}" if ref_summary else "")
            + "（见 `source/00_catalog.md` 的「跨领域参考素材」分区及 TSV 中的 `domain_code` 列；`findings.tsv` 另含 `evidence_basis` 证据性质列，引用 `mechanistic_prior` 机理先验须注明待实验验证）。\n"
            f"- 验收标准（`success_criteria`）与测试规程（`test_protocol`）必须严格对齐主领域「{domain_info['name']}」的标准指标与服役工况，严禁将参考领域指标或工况照搬为主领域验收门槛。\n"
            "- 允许在假设（`hypothesis`）与实验矩阵（`experimental_matrix`）中跨领域发散借鉴配方助剂、工艺路线或界面改性机理，并在 `evidence_citations` 中注明引用来源。\n"
            "- 凡引入跨领域配方/工艺思路，必须在 `risk_boundaries` 中显式写出跨材料体系迁移风险（如相容性、热/化学窗口、工艺适配性及需本轮实验验证的假设边界）。"
        )
    if instruction:
        prompt += (
            "\n\n【人工修订要求】请先读取 `source/current_plan.json`，严格按以下人工意见修订方案：\n"
            + instruction.strip()
        )

    plan, prov = runner(prompt, RD_PLAN_SCHEMA, _setup, settings, stage="rd_plan")
    provenances.append(prov)
    errs = validate_rd_plan(plan)
    if errs:
        raise AgentExecutionError("RD_PLAN_INVALID", "研发方案结构校验失败: " + "；".join(errs[:3]))
    return plan, provenances


def run_rd_feedback_pipeline(
    task: dict,
    domain_info: dict,
    settings: dict,
    *,
    runner: Callable[..., tuple[dict, dict]] = invoke_claude_sandbox,
    progress_cb: Callable[[str], None] | None = None,
    provenance_sink: list[dict] | None = None,
) -> tuple[dict, dict, str, list[dict]]:
    """Evaluate experimental feedback and produce a new 3-layer experiment_record material + audit."""
    provenances = provenance_sink if provenance_sink is not None else []
    if progress_cb:
        progress_cb("正在对比实验方案分析实测结果并整理实验记录")

    feedback = task.get("feedback_input") or {}
    combined_md = (
        f"# 任务编号\n{task['task_id']}\n\n"
        f"# 研发目标\n{task['goal_input']}\n\n"
        f"# 锁定实验方案\n```json\n{json.dumps(task.get('plan_draft') or {}, ensure_ascii=False, indent=2)}\n```\n\n"
        f"# 实验回流实测记录\n{feedback.get('notes', '')}\n\n"
        f"# 附件解析正文\n{feedback.get('attachment_markdown', '')}\n"
    )

    def _setup(work_dir: Path) -> None:
        build_readonly_sandbox(
            work_dir,
            metadata={
                "task_id": task["task_id"],
                "domain_code": task["domain_code"],
                "title": task["title"],
            },
            fulltext=combined_md,
        )

    std_metrics = (
        domain_info.get("standard_metrics") or ""
    ).strip() or "按领域通用中文专业指标命名"
    form_slots = (
        domain_info.get("formulation_slots") or ""
    ).strip() or "写明基材、各组分具体化学名/牌号/比例及测试载体"
    domain_rules = (domain_info.get("domain_rules") or "").strip()
    tpl_vars = {
        "domain_name": domain_info["name"],
        "standard_metrics": std_metrics,
        "formulation_slots": form_slots,
        "domain_rules": domain_rules,
    }

    fb_tpl = _profile_for(settings, "rd_feedback")["prompt_template"]
    prompt = render_prompt_template(fb_tpl, tpl_vars)
    prompt = _append_domain_rules_if_missing(prompt, fb_tpl, domain_rules)
    eval_out, prov1 = runner(prompt, RD_FEEDBACK_EVAL_SCHEMA, _setup, settings, stage="rd_feedback")
    provenances.append(prov1)
    errs = validate_rd_feedback_eval(eval_out)
    if errs:
        raise AgentExecutionError(
            "RD_FEEDBACK_INVALID", "回流生成的新素材结构未闭合: " + "；".join(errs[:3])
        )

    if progress_cb:
        progress_cb("正在核对新生成实验记录的数据准确性")

    new_material_draft = eval_out["new_material"]
    sanitize_three_layer_metrics(new_material_draft)

    def _audit_setup(work_dir: Path) -> None:
        build_readonly_sandbox(
            work_dir,
            metadata={"task_id": task["task_id"], "origin": "rd_loop"},
            fulltext=combined_md,
            extra_files={"extracted_draft.json": new_material_draft},
        )

    audit_tpl = _profile_for(settings, "rd_feedback_audit")["prompt_template"]
    audit_prompt = render_prompt_template(audit_tpl, tpl_vars)
    audit_prompt = _append_domain_rules_if_missing(audit_prompt, audit_tpl, domain_rules)
    audit_raw, prov2 = runner(
        audit_prompt, AUDIT_REPORT_SCHEMA, _audit_setup, settings, stage="rd_feedback_audit"
    )
    provenances.append(prov2)
    audit_errs = validate_audit_report(audit_raw)
    if audit_errs:
        raise AgentExecutionError(
            "AUDIT_INVALID", "回流素材核验报告无效: " + "；".join(audit_errs[:3])
        )

    audit_report = {"schema_valid": True, "closure_errors": [], **audit_raw}
    return eval_out, audit_report, combined_md, provenances
