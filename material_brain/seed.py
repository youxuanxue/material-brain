"""Idempotent demo seeder for waiting_human HITL experience and MB-RD-0001 task."""

from __future__ import annotations

from psycopg.types.json import Jsonb

from . import db


def seed_demo(conn, actor: str = "researcher") -> None:
    """Ensure 1 waiting_human rubber experiment record and 1 MB-RD-XXXX waiting_human task exist."""
    demo_rubber = {
        "title": "药用氯化丁基橡胶瓶塞硅化工艺优化实验记录（待人工核对）",
        "abstract_zh": "对比 1.5% 与 3.0% 硅油喷涂浓度对 20-G 针头穿刺落屑发生率与平均颗粒宽度的影响。",
        "study_units": [
            {
                "unit_id": "u1",
                "ordinal": 1,
                "question": "降低硅油喷涂浓度至 1.5% 能否在不升高穿刺力的前提下降低落屑率？",
                "design": "同批次氯化丁基胶塞分别采用 1.5% 与 3.0% 硅油喷涂后 121°C 灭菌，使用 20-G 针头穿刺 10 次。",
                "summary": "1.5% 硅油组落屑发生率降至 1.2%，平均颗粒宽度 38 um；3.0% 组存在硅油聚集风险。",
                "limit_text": "样本量每组 50 枚，仅覆盖 20-G 针头。",
                "samples": [
                    {
                        "sample_id": "s1",
                        "name": "CIIR-Si-3.0%",
                        "role": "当前基线",
                        "composition": "氯化丁基 + 3.0% 硅油",
                    },
                    {
                        "sample_id": "s2",
                        "name": "CIIR-Si-1.5%",
                        "role": "优化配方",
                        "composition": "氯化丁基 + 1.5% 硅油",
                    },
                ],
            }
        ],
        "measurements": [
            {
                "measurement_id": "m1",
                "unit_id": "u1",
                "sample_id": "s2",
                "metric": "落屑发生率",
                "value_text": "1.2",
                "unit": "%",
                "conditions": "20-G 针头, 10 次穿刺, 121°C 灭菌后",
                "baseline_delta": "较 3.0% 基线降低 2.2 pct",
                "locator_ids": ["l1"],
            }
        ],
        "findings": [
            {
                "finding_id": "f1",
                "unit_id": "u1",
                "relation_to_l1": "supports",
                "statement": "将硅油喷涂浓度降至 1.5% 可显著降低灭菌后穿刺落屑发生率。",
                "conditions": "20-G 针头穿刺，每组 50 枚",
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
                "quote": "1.5% 硅油喷涂组 20-G 针头穿刺 10 次落屑率 1.2%，平均颗粒宽度 38 um。",
                "evidence_role": "supports",
            }
        ],
    }
    demo_rubber_audit = {
        "schema_valid": True,
        "closure_errors": [],
        "precision_rate": 0.94,
        "recall_rate": 0.65,
        "summary": "落屑率数值准确，但遗漏了原文中“平均颗粒宽度 38 um”的定量实测，建议通过 HITL 补充后确认入库。",
        "flagged_items": [
            {
                "target_id": "f1",
                "issue": "评价仍为 unassessed，请确认是否升级为 supported_limited",
                "page": 1,
                "suggested_fix": "核对实验台账后在 HITL 面板修订或直接确认",
            }
        ],
        "missed_candidates": [
            {
                "description": "遗漏 CIIR-Si-1.5% 平均颗粒宽度 38 um 定量实测",
                "page": 1,
                "quote": "平均颗粒宽度 38 um",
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
            'demo-rubber-exp', 'medical-rubber', 'experiment_record', 'upload', %s,
            %s, %s, %s, 'waiting_human', 1, %s
        )
        ON CONFLICT (material_id) DO NOTHING
        """,
        (
            demo_rubber["title"],
            "## Page 1\n\n试验记录表：同批次氯化丁基胶塞经 121°C 湿热灭菌。\n3.0% 硅油组 20-G 针头穿刺 10 次落屑率 3.4%，平均颗粒宽度 52 um。\n1.5% 硅油喷涂组 20-G 针头穿刺 10 次落屑率 1.2%，平均颗粒宽度 38 um。",
            Jsonb(demo_rubber),
            Jsonb(demo_rubber_audit),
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
