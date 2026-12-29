"""Idempotent demo seeder for waiting_human HITL experience and MB-RD-0001 task."""

from __future__ import annotations

from psycopg.types.json import Jsonb

from . import db


def seed_demo(conn, actor: str = "researcher") -> None:
    """Ensure 1 waiting_human EPDM compound experiment record and 1 MB-RD-XXXX waiting_human task exist."""
    demo_elastomer = {
        "title": "过氧化物硫化 EPDM 混炼胶补强与压缩永久变形优化实验记录",
        "abstract_zh": "对比 2.5 phr 与 3.5 phr DCP 交联体系在白炭黑补强 EPDM 混炼胶中的拉伸强度、断裂伸长率及 100°C/24 h 压缩永久变形表现。",
        "study_units": [
            {
                "unit_id": "u1",
                "ordinal": 1,
                "question": "将 DCP 用量从 2.5 phr 提高至 3.5 phr 能否在保持断裂伸长率 > 300% 的前提下降低 EPDM 压缩永久变形？",
                "design": "以 EPDM 4045 100 phr、沉淀白炭黑 45 phr、硅烷偶联剂 Si-69 3 phr、石蜡油 20 phr 为基础配方，分别加入 2.5 phr 与 3.5 phr DCP，170°C × 15 min 模压硫化。",
                "summary": "3.5 phr DCP 组拉伸强度升至 14.8 MPa，100°C/24 h 压缩永久变形降至 18.5%，断裂伸长率保持 340%。",
                "limit_text": "仅测试 170°C 一段模压硫化，未考察二段热空气后硫化对压缩永久变形的进一步改善。",
                "samples": [
                    {
                        "sample_id": "s1",
                        "name": "EPDM-DCP-2.5",
                        "role": "当前基线",
                        "composition": "EPDM 4045 100 phr + 白炭黑 45 phr + Si-69 3 phr + 石蜡油 20 phr + DCP 2.5 phr；170°C × 15 min 硫化",
                        "process_route": "过氧化物硫化",
                        "material_family": "EPDM",
                    },
                    {
                        "sample_id": "s2",
                        "name": "EPDM-DCP-3.5",
                        "role": "优化配方",
                        "composition": "EPDM 4045 100 phr + 白炭黑 45 phr + Si-69 3 phr + 石蜡油 20 phr + DCP 3.5 phr；170°C × 15 min 硫化",
                        "process_route": "过氧化物硫化",
                        "material_family": "EPDM",
                    },
                ],
            }
        ],
        "measurements": [
            {
                "measurement_id": "m1",
                "unit_id": "u1",
                "sample_id": "s2",
                "metric": "拉伸强度",
                "value_text": "14.8",
                "unit": "MPa",
                "conditions": "23°C, ISO 37 哑铃型试样, 500 mm/min",
                "baseline_delta": "较 2.5 phr 基线提升 1.6 MPa",
                "locator_ids": ["l1"],
            }
        ],
        "findings": [
            {
                "finding_id": "f1",
                "unit_id": "u1",
                "relation_to_l1": "supports",
                "statement": "将过氧化物 DCP 用量提高至 3.5 phr 可显著提升白炭黑补强 EPDM 混炼胶拉伸强度并降低高温压缩永久变形。",
                "conditions": "170°C × 15 min 模压硫化，白炭黑 45 phr 体系",
                "assessment": "unassessed",
                "assessment_rationale": "待研发员对照原始实验台账核实后确认。",
                "measurement_ids": ["m1"],
                "locator_ids": ["l1"],
            }
        ],
        "locators": [
            {
                "locator_id": "l1",
                "page": 1,
                "section": "试验记录表",
                "quote": "EPDM-DCP-3.5 组 170°C × 15 min 硫化后拉伸强度 14.8 MPa，断裂伸长率 340%，100°C/24 h 压缩永久变形 18.5%。",
                "evidence_role": "supports",
            }
        ],
    }
    demo_elastomer_audit = {
        "schema_valid": True,
        "closure_errors": [],
        "precision_rate": 0.94,
        "recall_rate": 0.65,
        "summary": "拉伸强度数值准确，但遗漏了原文中“100°C/24 h 压缩永久变形 18.5%”的定量实测，建议直接修改补充后确认入库。",
        "flagged_items": [
            {
                "target_id": "f1",
                "issue": "评价仍为「未评价」，请确认是否调整为「有条件/有限支持」",
                "page": 1,
                "suggested_fix": "核对实验台账后在下方修改或直接确认入库",
            }
        ],
        "missed_candidates": [
            {
                "description": "遗漏 EPDM-DCP-3.5 100°C/24 h 压缩永久变形 18.5% 定量实测",
                "page": 1,
                "quote": "100°C/24 h 压缩永久变形 18.5%",
            }
        ],
    }
    conn.execute(
        """
        INSERT INTO materials (
            material_id, domain_code, material_type, origin_kind, title,
            parsed_markdown, three_layer_draft, audit_report, status, revision, created_by
        )
        VALUES (
            'demo-elastomer-exp', 'elastomer-compound', 'experiment_record', 'upload', %s,
            %s, %s, %s, 'waiting_human', 1, %s
        )
        ON CONFLICT (material_id) DO NOTHING
        """,
        (
            demo_elastomer["title"],
            "## Page 1\n\n试验记录表：EPDM 4045（100 phr）/ 沉淀白炭黑（45 phr）/ Si-69（3 phr）/ 石蜡油（20 phr），170°C × 15 min 模压硫化。\nEPDM-DCP-2.5 组拉伸强度 13.2 MPa，断裂伸长率 395%，100°C/24 h 压缩永久变形 26.4%。\nEPDM-DCP-3.5 组 170°C × 15 min 硫化后拉伸强度 14.8 MPa，断裂伸长率 340%，100°C/24 h 压缩永久变形 18.5%。",
            Jsonb(demo_elastomer),
            Jsonb(demo_elastomer_audit),
            actor,
        ),
    )

    existing = conn.execute("SELECT task_id FROM rd_tasks LIMIT 1").fetchone()
    if not existing:
        task = db.create_rd_task(
            conn,
            domain_code="separator-coating",
            goal_input="目标：在保持 25°C 离子电导率 >= 0.85 mS/cm 的前提下，将涂覆 PE 隔膜在 150°C/30min 下的热收缩率降至 <= 3%。",
            created_by=actor,
        )
        demo_plan = {
            "generated_title": "150°C 超低收缩 SiO2/交联PI 复合涂覆隔膜开发",
            "hypothesis": "在 20 nm SiO2/PVDF-HFP 体系中引入 10 wt% 交联聚酰亚胺粘结剂，可将 150°C 热收缩率进一步压低至 <= 3%，同时保持离子电导率 >= 0.85 mS/cm。",
            "evidence_citations": [
                {
                    "material_id": "paper-106",
                    "item_id": "m-1",
                    "relevance": "以已确认 SiO2/PE 涂覆隔膜的热收缩与离子电导率基线作为高耐温改性参考。",
                }
            ],
            "experimental_matrix": [
                {
                    "sample_name": "Ctrl-PVDF",
                    "role": "基线对照",
                    "formulation_or_process": "PE 16um + 20nm SiO2/PVDF-HFP (80:20)，双面涂覆 2 um",
                    "expected_effect": "150°C 热收缩率约 8–10%",
                },
                {
                    "sample_name": "PI-Mod-10",
                    "role": "交联改性组",
                    "formulation_or_process": "PE 16um + 20nm SiO2/PVDF-HFP/交联PI (80:10:10)，双面涂覆 2 um，110°C 烘干",
                    "expected_effect": "150°C 热收缩率 <= 3%，离子电导率 >= 0.85 mS/cm",
                },
            ],
            "test_protocol": "1. 裁取 100x100 mm 样品，150°C 烘箱保温 30 min 后测 MD/TD 热收缩率；2. 组装对称不锈钢电池在 25°C 下测 EIS 离子电导率。",
            "success_criteria": [
                {
                    "metric": "热收缩率",
                    "target": "<= 3.0",
                    "unit": "%",
                    "method": "150°C / 30 min 烘箱法",
                },
                {
                    "metric": "离子电导率",
                    "target": ">= 0.85",
                    "unit": "mS/cm",
                    "method": "25°C EIS 阻抗法",
                },
            ],
            "risk_boundaries": "PI 比例过高可能堵塞微孔导致电导率下降，建议严格控制在 10 wt% 以内。",
        }
        conn.execute(
            """
            UPDATE rd_tasks
               SET title = %s, plan_draft = %s, plan_status = 'waiting_human', revision = 2
             WHERE task_id = %s
            """,
            (demo_plan["generated_title"], Jsonb(demo_plan), task["task_id"]),
        )
