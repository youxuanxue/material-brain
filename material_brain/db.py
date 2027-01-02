"""PostgreSQL schema, Fernet model settings, MB-RD ID sequence, and dual-view projections."""

from __future__ import annotations

import os
import re
import secrets
import threading
from collections import Counter, OrderedDict
from urllib.parse import urlsplit
from uuid import uuid4

import psycopg
from cryptography.fernet import Fernet, InvalidToken
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from werkzeug.security import generate_password_hash

from .agent import (
    ALLOWED_EFFORTS,
    ALLOWED_EXTRACT_MODES,
    DEFAULT_AGENT_PROFILES,
    DEFAULT_AUTO_REFINE_ROUNDS,
    DEFAULT_BASE_URL,
    DEFAULT_EXTRACT_MODE,
    DEFAULT_MAX_ATTEMPTS,
    DEFAULT_MAX_BUDGET_USD,
    DEFAULT_MODEL,
    DEFAULT_TIMEOUT_SECONDS,
    DEFAULT_WORKER_CONCURRENCY,
    MAX_AUTO_REFINE_ROUNDS,
    MAX_MAX_ATTEMPTS,
    MAX_WORKER_CONCURRENCY,
    MIN_AUTO_REFINE_ROUNDS,
    MIN_MAX_ATTEMPTS,
    MIN_WORKER_CONCURRENCY,
    validate_agent_tools,
)
from .openai_runtime import DEFAULT_PROTOCOL, normalize_protocol
from .schemas import (
    DATA_ORIGIN_LABELS,
    MEASUREMENT_OBJECT_LABELS,
    humanize_conditions,
    humanize_metric,
    humanize_role,
    infer_data_origin,
    infer_evidence_basis,
    infer_metric_direction,
    strip_metric_unit_parens,
)


def connect():
    return psycopg.connect(os.environ["MATERIALSPACE_DSN"], row_factory=dict_row)


def init_schema(conn) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS instance_config (
            singleton boolean PRIMARY KEY CHECK (singleton),
            signing_key text NOT NULL,
            fernet_key text NOT NULL
        );

        CREATE TABLE IF NOT EXISTS accounts (
            username text PRIMARY KEY,
            password_hash text NOT NULL
        );

        CREATE TABLE IF NOT EXISTS model_settings (
            singleton boolean PRIMARY KEY CHECK (singleton),
            provider_base_url text,
            api_key_ciphertext bytea,
            model text,
            timeout_seconds integer,
            max_budget_usd numeric(8,2),
            worker_concurrency integer NOT NULL DEFAULT 3,
            max_attempts integer NOT NULL DEFAULT 3,
            auto_refine_rounds integer NOT NULL DEFAULT 2,
            extract_mode text NOT NULL DEFAULT 'staged',
            version integer NOT NULL DEFAULT 1,
            updated_by text NOT NULL DEFAULT 'system',
            updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
        );

        CREATE TABLE IF NOT EXISTS model_endpoints (
            endpoint_id text PRIMARY KEY,
            ordinal integer NOT NULL,
            name text NOT NULL,
            provider_base_url text NOT NULL,
            api_key_ciphertext bytea,
            model text NOT NULL,
            protocol text NOT NULL DEFAULT 'auto',
            proxy_url text NOT NULL DEFAULT '',
            enabled boolean NOT NULL DEFAULT true,
            updated_by text NOT NULL DEFAULT 'system',
            updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
        );

        CREATE TABLE IF NOT EXISTS domains (
            domain_code text PRIMARY KEY,
            name text NOT NULL,
            domain_group text NOT NULL DEFAULT '',
            authority_ref text NOT NULL DEFAULT '',
            description text NOT NULL DEFAULT '',
            focus_hints text NOT NULL DEFAULT '',
            standard_metrics text NOT NULL DEFAULT '',
            formulation_slots text NOT NULL DEFAULT '',
            domain_rules text NOT NULL DEFAULT '',
            created_at timestamptz NOT NULL DEFAULT clock_timestamp()
        );

        CREATE TABLE IF NOT EXISTS materials (
            material_id text PRIMARY KEY,
            domain_code text NOT NULL REFERENCES domains(domain_code),
            material_type text NOT NULL,
            origin_kind text NOT NULL,
            origin_task_id text,
            title text NOT NULL,
            source_uri text NOT NULL DEFAULT '',
            file_name text NOT NULL DEFAULT '',
            file_sha256 text NOT NULL DEFAULT '',
            file_bytes bytea,
            parsed_markdown text NOT NULL DEFAULT '',
            three_layer_draft jsonb,
            audit_report jsonb,
            reference_payload jsonb,
            status text NOT NULL DEFAULT 'draft',
            error_message text NOT NULL DEFAULT '',
            revision integer NOT NULL DEFAULT 1,
            confirmed_by text,
            confirmed_at timestamptz,
            created_by text NOT NULL,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
        );
        CREATE INDEX IF NOT EXISTS idx_materials_domain_status ON materials(domain_code, status);
        CREATE INDEX IF NOT EXISTS idx_materials_status_updated ON materials(status, updated_at DESC, created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_materials_confirmed_at ON materials(confirmed_at DESC NULLS LAST, updated_at DESC) WHERE status = 'confirmed';
        CREATE UNIQUE INDEX IF NOT EXISTS idx_materials_active_sha256 ON materials(file_sha256) WHERE status <> 'deleted' AND file_sha256 <> '';

        CREATE TABLE IF NOT EXISTS material_domains (
            material_id text NOT NULL REFERENCES materials(material_id) ON DELETE CASCADE,
            domain_code text NOT NULL REFERENCES domains(domain_code),
            is_primary boolean NOT NULL DEFAULT false,
            added_by text NOT NULL DEFAULT 'system',
            added_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY (material_id, domain_code)
        );
        CREATE INDEX IF NOT EXISTS idx_material_domains_domain ON material_domains(domain_code, material_id);

        CREATE SEQUENCE IF NOT EXISTS rd_task_seq START 1;

        CREATE TABLE IF NOT EXISTS rd_tasks (
            task_id text PRIMARY KEY,
            domain_code text NOT NULL REFERENCES domains(domain_code),
            reference_domains jsonb NOT NULL DEFAULT '[]'::jsonb,
            title text NOT NULL,
            title_customized boolean NOT NULL DEFAULT false,
            goal_input text NOT NULL,
            plan_draft jsonb,
            plan_status text NOT NULL DEFAULT 'draft',
            feedback_input jsonb,
            iteration_summary jsonb,
            produced_material_id text REFERENCES materials(material_id),
            error_message text NOT NULL DEFAULT '',
            revision integer NOT NULL DEFAULT 1,
            created_by text NOT NULL,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
        );

        CREATE TABLE IF NOT EXISTS agent_runs (
            run_id text PRIMARY KEY,
            target_kind text NOT NULL,
            target_id text NOT NULL,
            expected_revision integer NOT NULL,
            instruction text NOT NULL DEFAULT '',
            run_options jsonb NOT NULL DEFAULT '{}'::jsonb,
            state text NOT NULL DEFAULT 'queued',
            stage_detail text NOT NULL DEFAULT '排队等待 Agent 执行',
            provenance jsonb,
            error_code text NOT NULL DEFAULT '',
            error_message text NOT NULL DEFAULT '',
            created_by text NOT NULL,
            started_at timestamptz,
            heartbeat_at timestamptz,
            completed_at timestamptz
        );
        CREATE INDEX IF NOT EXISTS idx_agent_runs_state ON agent_runs(state, target_kind, target_id);
        CREATE INDEX IF NOT EXISTS idx_agent_runs_completed ON agent_runs(COALESCE(completed_at, started_at) DESC, run_id DESC);

        CREATE TABLE IF NOT EXISTS agent_profiles (
            agent_key text PRIMARY KEY,
            system_prompt text NOT NULL DEFAULT '',
            prompt_template text NOT NULL,
            allowed_tools jsonb NOT NULL,
            effort text NOT NULL DEFAULT '',
            model_override text NOT NULL DEFAULT '',
            timeout_override integer,
            max_budget_override numeric(8,2),
            is_customized boolean NOT NULL DEFAULT false,
            version integer NOT NULL DEFAULT 1,
            updated_by text NOT NULL DEFAULT 'system',
            updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
        );

        CREATE TABLE IF NOT EXISTS hitl_revisions (
            revision_event_id text PRIMARY KEY,
            target_kind text NOT NULL,
            target_id text NOT NULL,
            domain_code text NOT NULL DEFAULT '',
            action_type text NOT NULL,
            instruction text NOT NULL DEFAULT '',
            diff_summary jsonb NOT NULL DEFAULT '{}'::jsonb,
            actor text NOT NULL DEFAULT 'researcher',
            created_at timestamptz NOT NULL DEFAULT clock_timestamp()
        );
        CREATE INDEX IF NOT EXISTS idx_hitl_revisions_domain_time ON hitl_revisions(domain_code, created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_hitl_revisions_target ON hitl_revisions(target_kind, target_id, created_at DESC);

        ALTER TABLE model_settings ADD COLUMN IF NOT EXISTS proxy_url text NOT NULL DEFAULT '';
        ALTER TABLE model_settings ADD COLUMN IF NOT EXISTS worker_concurrency integer NOT NULL DEFAULT 3;
        ALTER TABLE model_settings ADD COLUMN IF NOT EXISTS max_attempts integer NOT NULL DEFAULT 3;
        ALTER TABLE model_settings ADD COLUMN IF NOT EXISTS auto_refine_rounds integer NOT NULL DEFAULT 2;
        ALTER TABLE model_settings ADD COLUMN IF NOT EXISTS extract_mode text NOT NULL DEFAULT 'staged';
        ALTER TABLE model_endpoints ADD COLUMN IF NOT EXISTS protocol text NOT NULL DEFAULT 'auto';
        ALTER TABLE materials ADD COLUMN IF NOT EXISTS pre_delete_status text;
        ALTER TABLE materials ADD COLUMN IF NOT EXISTS deleted_by text;
        ALTER TABLE materials ADD COLUMN IF NOT EXISTS deleted_at timestamptz;
        ALTER TABLE materials ADD COLUMN IF NOT EXISTS reference_payload jsonb;
        ALTER TABLE domains ADD COLUMN IF NOT EXISTS domain_group text NOT NULL DEFAULT '';
        ALTER TABLE domains ADD COLUMN IF NOT EXISTS authority_ref text NOT NULL DEFAULT '';
        ALTER TABLE domains ADD COLUMN IF NOT EXISTS standard_metrics text NOT NULL DEFAULT '';
        ALTER TABLE domains ADD COLUMN IF NOT EXISTS formulation_slots text NOT NULL DEFAULT '';
        ALTER TABLE domains ADD COLUMN IF NOT EXISTS domain_rules text NOT NULL DEFAULT '';
        ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS heartbeat_at timestamptz;
        ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS run_options jsonb NOT NULL DEFAULT '{}'::jsonb;
        ALTER TABLE rd_tasks ADD COLUMN IF NOT EXISTS reference_domains jsonb NOT NULL DEFAULT '[]'::jsonb;

        INSERT INTO material_domains (material_id, domain_code, is_primary, added_by, added_at)
        SELECT m.material_id, m.domain_code, true,
               COALESCE(NULLIF(m.created_by, ''), 'system'),
               COALESCE(m.created_at, clock_timestamp())
          FROM materials m
        ON CONFLICT (material_id, domain_code) DO UPDATE
           SET is_primary = true
         WHERE material_domains.is_primary = false;

        CREATE OR REPLACE FUNCTION sync_material_primary_domain() RETURNS trigger AS $$
        BEGIN
            IF TG_OP = 'UPDATE' AND OLD.domain_code IS DISTINCT FROM NEW.domain_code THEN
                UPDATE material_domains
                   SET is_primary = false
                 WHERE material_id = NEW.material_id
                   AND domain_code = OLD.domain_code;
            END IF;
            INSERT INTO material_domains (material_id, domain_code, is_primary, added_by, added_at)
            VALUES (
                NEW.material_id,
                NEW.domain_code,
                true,
                COALESCE(NULLIF(NEW.created_by, ''), 'system'),
                COALESCE(NEW.created_at, clock_timestamp())
            )
            ON CONFLICT (material_id, domain_code) DO UPDATE SET is_primary = true;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;

        DROP TRIGGER IF EXISTS trg_materials_sync_primary_domain ON materials;
        CREATE TRIGGER trg_materials_sync_primary_domain
            AFTER INSERT OR UPDATE OF domain_code ON materials
            FOR EACH ROW
            EXECUTE FUNCTION sync_material_primary_domain();
        """
    )
    trgm_row = conn.execute(
        """
        SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'pg_trgm') AS installed,
               EXISTS (SELECT 1 FROM pg_available_extensions WHERE name = 'pg_trgm') AS available,
               (SELECT rolsuper FROM pg_roles WHERE rolname = current_user) AS is_super
        """
    ).fetchone()
    if trgm_row and (trgm_row["installed"] or (trgm_row["available"] and trgm_row["is_super"])):
        if not trgm_row["installed"]:
            conn.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_materials_title_trgm ON materials USING gin (title gin_trgm_ops)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_materials_file_name_trgm ON materials USING gin (file_name gin_trgm_ops)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_materials_parsed_md_trgm ON materials USING gin (parsed_markdown gin_trgm_ops)"
        )
    conn.execute(
        """
        INSERT INTO instance_config (singleton, signing_key, fernet_key)
        VALUES (true, %s, %s)
        ON CONFLICT (singleton) DO NOTHING
        """,
        (secrets.token_hex(48), Fernet.generate_key().decode("ascii")),
    )
    conn.execute(
        "INSERT INTO model_settings (singleton) VALUES (true) ON CONFLICT (singleton) DO NOTHING"
    )
    ep_count = conn.execute("SELECT count(*) AS n FROM model_endpoints").fetchone()["n"]
    if ep_count == 0:
        ms = conn.execute("SELECT * FROM model_settings WHERE singleton = true").fetchone() or {}
        conn.execute(
            """
            INSERT INTO model_endpoints (
                endpoint_id, ordinal, name, provider_base_url, api_key_ciphertext,
                model, proxy_url, enabled, updated_by
            )
            VALUES ('ep-primary', 1, '主模型服务', %s, %s, %s, %s, true, %s)
            ON CONFLICT (endpoint_id) DO NOTHING
            """,
            (
                (ms.get("provider_base_url") or "").strip() or DEFAULT_BASE_URL,
                ms.get("api_key_ciphertext"),
                (ms.get("model") or "").strip() or DEFAULT_MODEL,
                (ms.get("proxy_url") or "").strip(),
                ms.get("updated_by") or "system",
            ),
        )

    defaults = [
        (
            "separator-coating",
            "电池隔膜",
            "电化学储能",
            "CPC H01M 50/40",
            "电化学电池隔膜与功能复合膜组件（涵盖聚烯烃基膜、表面涂覆、静电纺丝、有机-无机共混复合、化学接枝及兼具隔膜功能的凝胶复合膜体系；锚定 CPC H01M 50/40）",
            "关注高温热收缩率（130–180°C）、离子电导率、透气度与孔隙结构、电解液润湿与吸液率、机械穿刺/拉伸强度及循环/倍率服役表现",
            "隔膜总厚度 (μm)、基底厚度 (μm，仅涂覆/接枝路线)、涂层厚度 (μm，若原文仅给基底与总厚度可注明差值推算)、孔隙率 (%，严格区分基膜 substrate / 涂层 coating_layer / 复合隔膜 composite_separator)、平均孔径 (nm 或 μm)、透气度 (s/100 mL)、接触角 (°)、吸液率 (%)、离子电导率 (S cm^-1 或 mS cm^-1)、锂离子迁移数、热收缩率 (%，必标 MD/TD/area_based 口径与温度/保温时长)、SET 自熄时间 (s g^-1 或 s)、剥离强度 (N mm^-1 或 N m^-1)、涂层负载量 (mg cm^-2)、熔融/分解温度 (°C)、拉伸强度 (MPa)、穿刺强度 (N 或 gf)、初始放电容量 (mAh g^-1)、容量保持率 (%)、库仑效率 (%)、高倍率相对容量 (%)",
            "【通用要素】技术路线类别（表面涂覆 / 有机-无机共混复合 / 静电纺丝 / 化学接枝 / 相分离自支撑膜 / 凝胶复合膜）、材料体系家族、改性标签（modification_tags）；【独立测试体系（test_systems[]）】半电池/全电池/对称电池/离子电导率池的正极活性物质与集流体（如 LiCoO2/铝箔）、负极具体活性材料与集流体（如 MCMB/铜箔、石墨/铜箔、金属锂）、电解液组分浓度、电极厚度/面载量与测试倍率温区；【涂覆/接枝路线】基底材质与牌号/厚度/孔隙率、单/双面改性、改性层厚度、功能填料化学名·粒径(D50)/比表面积(BET)等物性(specs)与质量比/含量、粘结剂化学名·分子量(Mw)/粘度等物性(specs)与质量比/含量（严禁颠倒填料与粘结剂比例）、浆料溶剂组成与固液比；【自支撑复合/电纺路线】成膜聚合物基体与浓度/分子量(specs)、功能填料粒径与配比、成膜工艺参数（静电纺丝/NIPS 相分离/热亚胺化等，无独立基膜时无需强填基底）",
            "1. 测试体系隔离：半电池/全电池/对称电池中的正极、负极活性物质、集流体与电解液必须归入 test_systems[]，严禁塞入隔膜样品的 ingredients[]。\n2. 测量对象口径：孔隙率与厚度必须严格区分 substrate（基膜）、coating_layer（涂层）与 composite_separator（复合隔膜），不得混用或模糊归类。\n3. 热收缩率口径：每条热收缩率 measurements[] 必须明确标注方向/面积口径（MD / TD / area_based）及测试温度与保温时长（如 150°C, 1 h）。\n4. 配方比例校验：涂覆浆料中功能填料（如 Al2O3/SiO2/勃姆石）与粘结剂（如 PVDF/PAA/CMC）的质量比或固含量比例严禁颠倒。",
        ),
        (
            "elastomer-compound",
            "弹性体混炼胶配方",
            "高分子弹性体与密封材料",
            "ASTM D2000 / ISO 37 / ISO 815 / CPC C08L 21/00",
            "通用与特种弹性体混炼胶配方体系（涵盖 EPDM、硅橡胶 VMQ、卤化丁基 BIIR/CIIR、SBR/NR 共混胶、弹性体发泡及补强/交联/防老助剂体系；锚定 ASTM D2000 / ISO 37 / ISO 815 / CPC C08L 21/00）",
            "关注硫化流变特性（ML/MH/ts2/t90）、门尼粘度、邵氏A硬度、拉伸强度与定伸应力（M100/M300）、断裂伸长率、撕裂强度、压缩永久变形、回弹性、溶胀率、交联密度及耐热空气/介质老化保留率",
            "门尼粘度 (MU)、最低转矩 ML (dN·m)、最高转矩 MH (dN·m)、焦烧时间 ts2 (min)、正硫化时间 t90 (min)、邵氏A硬度 (Shore A)、拉伸强度 (MPa)、100%定伸应力 M100 (MPa)、300%定伸应力 M300 (MPa)、断裂伸长率 (%)、撕裂强度 (kN/m 或 N/mm)、压缩永久变形 (%)、回弹性 (%)、溶胀率 (%)、交联密度 (mol cm^-3)、热空气/介质老化保留率 (%)",
            "【通用要素】技术路线类别（过氧化物硫化 / 硫黄硫化 / 混合硫化 / 弹性体发泡 / 表面改性）、材料体系家族（EPDM / VMQ硅橡胶 / BIIR·CIIR / EPDM-SBR共混 / NR等）；【配方槽位（phr）】原胶牌号与乙烯/丙烯/第三单体（ENB·DCPD）含量及门尼粘度（100°C/125°C）、补强与填充填料种类及份数（phr）、偶联剂（如硅烷）种类与 phr、硫化剂种类与有效含量（phr）、促进剂/助交联剂（phr）、活化剂（ZnO/硬脂酸等，phr）、操作油/增塑剂（phr）、防老剂（phr）、白色着色剂及其他助剂与用量（phr）；【混炼与硫化工艺】密炼/开炼温度与时间、一段模压硫化温度/时间/压力、二段后硫化温度/时间",
            "1. 工艺与性能隔离：密炼/开炼温度时间、一段模压硫化温度/时间/压力及二段后硫化工艺参数必须归入样品或工艺的 process_params[]，严禁塞入性能结果 measurements[]。\n2. 助剂分列（phr）：ZnO、硬脂酸、防老剂、促进剂、硫化剂、操作油及填料等配合剂须逐项分列于 ingredients[]，并统一保留 phr 份数单位。\n3. 硫化与老化条件：不同硫化体系（过氧化物硫化 / 硫黄硫化 / 混合硫化）必须清晰区分；力学与压缩永久变形等指标须明确标注老化前（unaged）或热空气/介质老化后（aged）及老化温度时长。",
        ),
    ]
    old_names = ("", "隔膜涂层")
    old_descs = (
        "",
        "锂电池隔膜陶瓷/聚合物耐热涂层体系",
    )
    old_hints = (
        "",
        "关注热收缩率（130–180°C）、离子电导率、涂覆配方、粘结剂与表面形貌",
    )
    old_metrics = (
        "",
        "基底厚度 (μm)、隔膜总厚度 (μm)、涂层厚度 (μm，若原文仅给基底与总厚度可注明差值推算)、孔隙率 (%)、平均孔径 (nm 或 μm)、透气度 (s/100 mL)、接触角 (°)、吸液率 (%)、离子电导率 (S cm^-1 或 mS cm^-1)、热收缩率 (%)、拉伸强度 (MPa)、穿刺强度 (N 或 gf)、初始放电容量 (mAh g^-1)、容量保持率 (%)、库仑效率 (%)、高倍率相对容量 (%)",
        "隔膜总厚度 (μm)、基底厚度 (μm，仅涂覆/接枝路线)、涂层厚度 (μm，若原文仅给基底与总厚度可注明差值推算)、孔隙率 (%)、平均孔径 (nm 或 μm)、透气度 (s/100 mL)、接触角 (°)、吸液率 (%)、离子电导率 (S cm^-1 或 mS cm^-1)、锂离子迁移数、热收缩率 (%)、熔融/分解温度 (°C)、拉伸强度 (MPa)、穿刺强度 (N 或 gf)、初始放电容量 (mAh g^-1)、容量保持率 (%)、库仑效率 (%)、高倍率相对容量 (%)",
    )
    old_slots = (
        "",
        "基底材质与牌号/厚度/孔隙率；改性方式（双面涂覆/单面涂覆/复合）；功能填料化学名、粒径与质量比/含量；粘结剂化学名与质量比/含量（严禁颠倒填料与粘结剂比例）；浆料溶剂组成与比例；电池测试须写明正极活性物质与集流体（如 LiCoO2/铝箔）、负极具体活性材料与集流体（如 MCMB 介相碳微球/铜箔、石墨/铜箔、金属锂，勿笼统写碳负极）、电解液组分浓度及电极厚度/面容量",
        "【通用要素】技术路线类别（表面涂覆 / 有机-无机共混复合 / 静电纺丝 / 化学接枝 / 相分离自支撑膜 / 凝胶复合膜）、材料体系家族、电池测试正极活性物质与集流体（如 LiCoO2/铝箔）、负极具体活性材料与集流体（如 MCMB 介相碳微球/铜箔、石墨/铜箔、金属锂，勿笼统写碳负极）、电解液组分浓度及电极厚度/面容量；【涂覆/接枝路线】基底材质与牌号/厚度/孔隙率、单/双面改性、改性层厚度、功能填料化学名·粒径与质量比/含量、粘结剂化学名与质量比/含量（严禁颠倒填料与粘结剂比例）、浆料溶剂组成与固液比；【自支撑复合/电纺路线】成膜聚合物基体与浓度、功能填料粒径与配比、成膜工艺参数（静电纺丝/NIPS 相分离/热亚胺化等，无独立基膜时无需强填基底）",
    )
    for code, name, group, auth_ref, desc, hints, std_metrics, form_slots, d_rules in defaults:
        conn.execute(
            """
            INSERT INTO domains (
                domain_code, name, domain_group, authority_ref,
                description, focus_hints, standard_metrics, formulation_slots, domain_rules
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (domain_code) DO UPDATE
               SET name = CASE WHEN domains.name = ANY(%s) THEN EXCLUDED.name ELSE domains.name END,
                   domain_group = CASE WHEN domains.domain_group = '' THEN EXCLUDED.domain_group ELSE domains.domain_group END,
                   authority_ref = CASE WHEN domains.authority_ref = '' THEN EXCLUDED.authority_ref ELSE domains.authority_ref END,
                   description = CASE WHEN domains.description = ANY(%s) THEN EXCLUDED.description ELSE domains.description END,
                   focus_hints = CASE WHEN domains.focus_hints = ANY(%s) THEN EXCLUDED.focus_hints ELSE domains.focus_hints END,
                   standard_metrics = CASE WHEN domains.standard_metrics = ANY(%s) THEN EXCLUDED.standard_metrics ELSE domains.standard_metrics END,
                   formulation_slots = CASE WHEN domains.formulation_slots = ANY(%s) THEN EXCLUDED.formulation_slots ELSE domains.formulation_slots END,
                   domain_rules = CASE WHEN domains.domain_rules = '' THEN EXCLUDED.domain_rules ELSE domains.domain_rules END
            """,
            (
                code,
                name,
                group,
                auth_ref,
                desc,
                hints,
                std_metrics,
                form_slots,
                d_rules,
                list(old_names),
                list(old_descs),
                list(old_hints),
                list(old_metrics),
                list(old_slots),
            ),
        )

    for key, meta in DEFAULT_AGENT_PROFILES.items():
        conn.execute(
            """
            INSERT INTO agent_profiles (
                agent_key, system_prompt, prompt_template, allowed_tools, effort
            )
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (agent_key) DO UPDATE
               SET prompt_template = EXCLUDED.prompt_template,
                   effort = EXCLUDED.effort
             WHERE agent_profiles.is_customized = false
            """,
            (
                key,
                meta["default_system_prompt"],
                meta["default_prompt_template"],
                Jsonb(meta["default_tools"]),
                meta["default_effort"],
            ),
        )


def upsert_account(conn, username: str, password: str) -> None:
    conn.execute(
        """
        INSERT INTO accounts (username, password_hash) VALUES (%s, %s)
        ON CONFLICT (username) DO UPDATE SET password_hash = EXCLUDED.password_hash
        """,
        (username.strip(), generate_password_hash(password)),
    )


def _fernet(conn) -> Fernet:
    row = conn.execute("SELECT fernet_key FROM instance_config WHERE singleton = true").fetchone()
    return Fernet(row["fernet_key"].encode("ascii"))


def mask_api_key(secret: str) -> str:
    """Return a redacted preview keeping only the leading/trailing 4 characters."""
    s = (secret or "").strip()
    if not s:
        return ""
    if len(s) > 8:
        return f"{s[:4]}****{s[-4:]}"
    if len(s) > 4:
        return f"{s[:2]}****{s[-2:]}"
    return "****"


def _decrypt_cipher(conn, cipher) -> str:
    if not cipher:
        return ""
    try:
        return _fernet(conn).decrypt(bytes(cipher)).decode("utf-8").strip()
    except (InvalidToken, ValueError, UnicodeDecodeError):
        return ""


def _validate_endpoint_fields(
    *, provider_base_url: str, model: str, proxy_url: str = ""
) -> tuple[str, str, str]:
    url = provider_base_url.strip().rstrip("/")
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("服务地址必须是合法的 HTTPS URL（不含查询参数或凭据）")
    proxy = proxy_url.strip()
    if proxy:
        p_parsed = urlsplit(proxy)
        if (
            p_parsed.scheme not in ("http", "https")
            or not p_parsed.hostname
            or p_parsed.username
            or p_parsed.password
            or p_parsed.query
            or p_parsed.fragment
        ):
            raise ValueError("网络代理必须是合法的 http:// 或 https:// URL")
    model_name = model.strip()
    if not model_name or model_name.startswith("-"):
        raise ValueError("模型名称必填且不能以 '-' 开头")
    return url, model_name, proxy


def load_model_settings(conn, *, include_secret: bool = False) -> dict:
    row = conn.execute("SELECT * FROM model_settings WHERE singleton = true").fetchone() or {}

    ep_rows = conn.execute(
        "SELECT * FROM model_endpoints ORDER BY ordinal ASC, endpoint_id ASC"
    ).fetchall()
    endpoints: list[dict] = []
    for ep in ep_rows:
        eff_key = _decrypt_cipher(conn, ep.get("api_key_ciphertext"))
        key_src = "db" if eff_key else "unset"
        eff_url = (ep.get("provider_base_url") or "").strip() or DEFAULT_BASE_URL
        eff_model = (ep.get("model") or "").strip() or DEFAULT_MODEL
        eff_protocol = normalize_protocol(ep.get("protocol"))
        eff_proxy = (ep.get("proxy_url") or "").strip()
        item = {
            "endpoint_id": ep["endpoint_id"],
            "ordinal": int(ep["ordinal"]),
            "name": ep["name"],
            "provider_base_url": eff_url,
            "model": eff_model,
            "protocol": eff_protocol,
            "proxy_url": eff_proxy,
            "enabled": bool(ep["enabled"]),
            "api_key_configured": bool(eff_key),
            "api_key_masked": mask_api_key(eff_key),
            "api_key_source": key_src,
            "updated_by": ep.get("updated_by") or "system",
        }
        if include_secret:
            item["api_key"] = eff_key
        endpoints.append(item)

    primary_ep = next((e for e in endpoints if e["enabled"]), None) or (
        endpoints[0] if endpoints else None
    )
    if primary_ep:
        effective_url = primary_ep["provider_base_url"]
        url_source = "db"
        effective_model = primary_ep["model"]
        model_source = "db"
        effective_proxy = primary_ep["proxy_url"]
        proxy_source = "db" if effective_proxy else "unset"
        effective_key = primary_ep.get("api_key", "") if include_secret else ""
        key_configured = primary_ep["api_key_configured"]
        key_masked = primary_ep["api_key_masked"]
        key_source = primary_ep["api_key_source"]
    else:
        effective_key = _decrypt_cipher(conn, row.get("api_key_ciphertext"))
        key_configured = bool(effective_key)
        key_masked = mask_api_key(effective_key)
        key_source = "db" if effective_key else "unset"
        effective_url = (row.get("provider_base_url") or "").strip() or DEFAULT_BASE_URL
        url_source = "db" if row.get("provider_base_url") else "default"
        effective_model = (row.get("model") or "").strip() or DEFAULT_MODEL
        model_source = "db" if row.get("model") else "default"
        effective_proxy = (row.get("proxy_url") or "").strip()
        proxy_source = "db" if effective_proxy else "unset"

    raw_attempts = row.get("max_attempts")
    raw_refine = row.get("auto_refine_rounds")
    raw_extract_mode = (row.get("extract_mode") or "").strip()
    extract_mode = (
        raw_extract_mode if raw_extract_mode in ALLOWED_EXTRACT_MODES else DEFAULT_EXTRACT_MODE
    )
    result = {
        "provider_base_url": effective_url,
        "provider_base_url_source": url_source,
        "api_key_configured": key_configured,
        "api_key_masked": key_masked,
        "api_key_source": key_source,
        "model": effective_model,
        "model_source": model_source,
        "protocol": primary_ep["protocol"] if primary_ep else DEFAULT_PROTOCOL,
        "proxy_url": effective_proxy,
        "proxy_url_source": proxy_source,
        "timeout_seconds": int(row.get("timeout_seconds") or DEFAULT_TIMEOUT_SECONDS),
        "max_budget_usd": float(row.get("max_budget_usd") or DEFAULT_MAX_BUDGET_USD),
        "worker_concurrency": max(
            MIN_WORKER_CONCURRENCY,
            min(
                MAX_WORKER_CONCURRENCY,
                int(row.get("worker_concurrency") or DEFAULT_WORKER_CONCURRENCY),
            ),
        ),
        "max_attempts": max(
            MIN_MAX_ATTEMPTS,
            min(
                MAX_MAX_ATTEMPTS,
                int(DEFAULT_MAX_ATTEMPTS if raw_attempts is None else raw_attempts),
            ),
        ),
        "auto_refine_rounds": max(
            MIN_AUTO_REFINE_ROUNDS,
            min(
                MAX_AUTO_REFINE_ROUNDS,
                int(DEFAULT_AUTO_REFINE_ROUNDS if raw_refine is None else raw_refine),
            ),
        ),
        "extract_mode": extract_mode,
        "endpoints": endpoints,
        "enabled_endpoint_count": sum(1 for e in endpoints if e["enabled"]),
        "version": int(row.get("version") or 1),
        "updated_by": row.get("updated_by") or "system",
        "updated_at": row.get("updated_at"),
        "agent_profiles": load_agent_profiles(conn),
    }
    if include_secret:
        result["api_key"] = effective_key
    return result


def load_agent_profiles(conn) -> dict[str, dict]:
    rows = {r["agent_key"]: r for r in conn.execute("SELECT * FROM agent_profiles").fetchall()}
    profiles: dict[str, dict] = {}
    for key, meta in DEFAULT_AGENT_PROFILES.items():
        row = rows.get(key) or {}
        is_customized = bool(row.get("is_customized", False))
        profiles[key] = {
            "agent_key": key,
            "name": meta["name"],
            "group": meta["group"],
            "short_desc": meta["short_desc"],
            "description": meta["description"],
            "variables": meta["variables"],
            "schema_name": meta["schema_name"],
            "schema_label": meta["schema_label"],
            "schema_preview": meta["schema_preview"],
            "system_prompt": (
                row.get("system_prompt", meta["default_system_prompt"])
                if is_customized
                else meta["default_system_prompt"]
            ),
            "prompt_template": (
                row.get("prompt_template", meta["default_prompt_template"])
                if is_customized
                else meta["default_prompt_template"]
            ),
            "allowed_tools": list(
                row.get("allowed_tools")
                if is_customized and row.get("allowed_tools") is not None
                else meta["default_tools"]
            ),
            "effort": (
                row.get("effort", meta["default_effort"])
                if is_customized
                else meta["default_effort"]
            ),
            "default_effort": meta["default_effort"],
            "model_override": row.get("model_override", ""),
            "timeout_override": row.get("timeout_override"),
            "max_budget_override": float(row["max_budget_override"])
            if row.get("max_budget_override") is not None
            else None,
            "is_customized": is_customized,
            "version": int(row.get("version") or 1),
            "updated_by": row.get("updated_by") or "system",
            "updated_at": row.get("updated_at"),
        }
    return profiles


def save_agent_profile(
    conn,
    agent_key: str,
    *,
    system_prompt: str,
    prompt_template: str,
    allowed_tools: list[str],
    effort: str,
    model_override: str,
    timeout_override: int | None,
    max_budget_override: float | None,
    actor: str,
) -> dict:
    if agent_key not in DEFAULT_AGENT_PROFILES:
        raise LookupError(f"未找到 Agent 配置: {agent_key}")
    tpl = prompt_template.strip()
    if not tpl:
        raise ValueError("任务 Prompt 模板不能为空")
    tools = validate_agent_tools(allowed_tools)
    eff = effort.strip()
    if eff not in ALLOWED_EFFORTS:
        raise ValueError("推理强度无效")
    model_name = model_override.strip()
    if model_name.startswith("-"):
        raise ValueError("专属模型名称不能以 '-' 开头")
    if timeout_override is not None and not 10 <= timeout_override <= 1800:
        raise ValueError("专属超时时间须在 10 到 1800 秒之间")
    if max_budget_override is not None and not 0.05 <= max_budget_override <= 20:
        raise ValueError("专属预算上限须在 0.05 到 20 USD 之间")

    conn.execute(
        """
        UPDATE agent_profiles
           SET system_prompt = %s,
               prompt_template = %s,
               allowed_tools = %s,
               effort = %s,
               model_override = %s,
               timeout_override = %s,
               max_budget_override = %s,
               is_customized = true,
               version = version + 1,
               updated_by = %s,
               updated_at = clock_timestamp()
         WHERE agent_key = %s
        """,
        (
            system_prompt.strip(),
            tpl,
            Jsonb(tools),
            eff,
            model_name,
            timeout_override,
            max_budget_override,
            actor,
            agent_key,
        ),
    )
    return load_agent_profiles(conn)[agent_key]


def reset_agent_profile(conn, agent_key: str, *, actor: str) -> dict:
    if agent_key not in DEFAULT_AGENT_PROFILES:
        raise LookupError(f"未找到 Agent 配置: {agent_key}")
    meta = DEFAULT_AGENT_PROFILES[agent_key]
    conn.execute(
        """
        UPDATE agent_profiles
           SET system_prompt = %s,
               prompt_template = %s,
               allowed_tools = %s,
               effort = %s,
               model_override = '',
               timeout_override = NULL,
               max_budget_override = NULL,
               is_customized = false,
               version = version + 1,
               updated_by = %s,
               updated_at = clock_timestamp()
         WHERE agent_key = %s
        """,
        (
            meta["default_system_prompt"],
            meta["default_prompt_template"],
            Jsonb(meta["default_tools"]),
            meta["default_effort"],
            actor,
            agent_key,
        ),
    )
    return load_agent_profiles(conn)[agent_key]


def _validate_extract_mode(extract_mode: str | None) -> str | None:
    if extract_mode is None:
        return None
    mode = str(extract_mode).strip()
    if mode not in ALLOWED_EXTRACT_MODES:
        raise ValueError("不支持的抽取模式，允许值为 " + " 或 ".join(ALLOWED_EXTRACT_MODES))
    return mode


def save_runtime_globals(
    conn,
    *,
    timeout_seconds: int,
    max_budget_usd: float,
    worker_concurrency: int = DEFAULT_WORKER_CONCURRENCY,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    auto_refine_rounds: int = DEFAULT_AUTO_REFINE_ROUNDS,
    extract_mode: str | None = None,
    expected_version: int,
    actor: str,
) -> dict:
    if not 10 <= timeout_seconds <= 1800:
        raise ValueError("超时时间须在 10 到 1800 秒之间")
    if not 0.05 <= max_budget_usd <= 20:
        raise ValueError("单次预算须在 0.05 到 20 USD 之间")
    if not MIN_WORKER_CONCURRENCY <= int(worker_concurrency) <= MAX_WORKER_CONCURRENCY:
        raise ValueError(
            f"并发任务数须在 {MIN_WORKER_CONCURRENCY} 到 {MAX_WORKER_CONCURRENCY} 之间"
        )
    if not MIN_MAX_ATTEMPTS <= int(max_attempts) <= MAX_MAX_ATTEMPTS:
        raise ValueError(f"最大尝试次数须在 {MIN_MAX_ATTEMPTS} 到 {MAX_MAX_ATTEMPTS} 之间")
    if not MIN_AUTO_REFINE_ROUNDS <= int(auto_refine_rounds) <= MAX_AUTO_REFINE_ROUNDS:
        raise ValueError(
            f"自动修复轮数须在 {MIN_AUTO_REFINE_ROUNDS} 到 {MAX_AUTO_REFINE_ROUNDS} 之间"
        )
    validated_mode = _validate_extract_mode(extract_mode)
    if validated_mode is not None:
        cur = conn.execute(
            """
            UPDATE model_settings
               SET timeout_seconds = %s,
                   max_budget_usd = %s,
                   worker_concurrency = %s,
                   max_attempts = %s,
                   auto_refine_rounds = %s,
                   extract_mode = %s,
                   version = version + 1,
                   updated_by = %s,
                   updated_at = clock_timestamp()
             WHERE singleton = true AND version = %s
            """,
            (
                timeout_seconds,
                max_budget_usd,
                int(worker_concurrency),
                int(max_attempts),
                int(auto_refine_rounds),
                validated_mode,
                actor,
                expected_version,
            ),
        )
    else:
        cur = conn.execute(
            """
            UPDATE model_settings
               SET timeout_seconds = %s,
                   max_budget_usd = %s,
                   worker_concurrency = %s,
                   max_attempts = %s,
                   auto_refine_rounds = %s,
                   extract_mode = COALESCE(NULLIF(extract_mode, ''), 'staged'),
                   version = version + 1,
                   updated_by = %s,
                   updated_at = clock_timestamp()
             WHERE singleton = true AND version = %s
            """,
            (
                timeout_seconds,
                max_budget_usd,
                int(worker_concurrency),
                int(max_attempts),
                int(auto_refine_rounds),
                actor,
                expected_version,
            ),
        )
    if cur.rowcount != 1:
        raise ValueError("配置版本冲突，请刷新页面后重试")
    return load_model_settings(conn, include_secret=False)


def _normalize_endpoint_ordinals(conn) -> None:
    rows = conn.execute(
        "SELECT endpoint_id FROM model_endpoints ORDER BY ordinal ASC, endpoint_id ASC"
    ).fetchall()
    for idx, r in enumerate(rows, start=1):
        conn.execute(
            "UPDATE model_endpoints SET ordinal = %s WHERE endpoint_id = %s",
            (idx, r["endpoint_id"]),
        )


def upsert_model_endpoint(
    conn,
    *,
    endpoint_id: str = "",
    name: str,
    provider_base_url: str,
    api_key: str = "",
    model: str,
    protocol: str = DEFAULT_PROTOCOL,
    proxy_url: str = "",
    enabled: bool = True,
    actor: str,
) -> dict:
    clean_name = name.strip()
    if not clean_name:
        raise ValueError("服务名称必填")
    url, model_name, proxy = _validate_endpoint_fields(
        provider_base_url=provider_base_url, model=model, proxy_url=proxy_url
    )
    clean_protocol = normalize_protocol(protocol)
    cipher = _fernet(conn).encrypt(api_key.strip().encode("utf-8")) if api_key.strip() else None
    eid = endpoint_id.strip()
    if eid:
        existing = conn.execute(
            "SELECT endpoint_id FROM model_endpoints WHERE endpoint_id = %s", (eid,)
        ).fetchone()
        if not existing:
            raise LookupError(f"未找到模型服务节点: {eid}")
        if not enabled:
            other_enabled = conn.execute(
                "SELECT count(*) AS n FROM model_endpoints WHERE enabled = true AND endpoint_id <> %s",
                (eid,),
            ).fetchone()["n"]
            if other_enabled == 0:
                raise ValueError("至少需要保留 1 个启用的模型服务节点")
        if cipher is not None:
            conn.execute(
                """
                UPDATE model_endpoints
                   SET name = %s, provider_base_url = %s, api_key_ciphertext = %s,
                       model = %s, protocol = %s, proxy_url = %s, enabled = %s,
                       updated_by = %s, updated_at = clock_timestamp()
                 WHERE endpoint_id = %s
                """,
                (clean_name, url, cipher, model_name, clean_protocol, proxy, enabled, actor, eid),
            )
        else:
            conn.execute(
                """
                UPDATE model_endpoints
                   SET name = %s, provider_base_url = %s, model = %s, protocol = %s,
                       proxy_url = %s, enabled = %s, updated_by = %s,
                       updated_at = clock_timestamp()
                 WHERE endpoint_id = %s
                """,
                (clean_name, url, model_name, clean_protocol, proxy, enabled, actor, eid),
            )
    else:
        if cipher is None:
            raise ValueError("新增模型服务必须填写访问密钥")
        eid = f"ep-{uuid4().hex[:8]}"
        max_ord = conn.execute(
            "SELECT COALESCE(MAX(ordinal), 0) AS m FROM model_endpoints"
        ).fetchone()["m"]
        conn.execute(
            """
            INSERT INTO model_endpoints (
                endpoint_id, ordinal, name, provider_base_url, api_key_ciphertext,
                model, protocol, proxy_url, enabled, updated_by
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                eid,
                int(max_ord) + 1,
                clean_name,
                url,
                cipher,
                model_name,
                clean_protocol,
                proxy,
                enabled,
                actor,
            ),
        )
    return load_model_settings(conn, include_secret=False)


def move_model_endpoint(conn, endpoint_id: str, direction: str) -> dict:
    rows = conn.execute(
        "SELECT endpoint_id FROM model_endpoints ORDER BY ordinal ASC, endpoint_id ASC"
    ).fetchall()
    ids = [r["endpoint_id"] for r in rows]
    if endpoint_id not in ids:
        raise LookupError(f"未找到模型服务节点: {endpoint_id}")
    idx = ids.index(endpoint_id)
    if direction == "up" and idx > 0:
        ids[idx - 1], ids[idx] = ids[idx], ids[idx - 1]
    elif direction == "down" and idx < len(ids) - 1:
        ids[idx + 1], ids[idx] = ids[idx], ids[idx + 1]
    for new_ord, eid in enumerate(ids, start=1):
        conn.execute(
            "UPDATE model_endpoints SET ordinal = %s WHERE endpoint_id = %s", (new_ord, eid)
        )
    return load_model_settings(conn, include_secret=False)


def toggle_model_endpoint(conn, endpoint_id: str, *, actor: str) -> dict:
    row = conn.execute(
        "SELECT endpoint_id, enabled FROM model_endpoints WHERE endpoint_id = %s", (endpoint_id,)
    ).fetchone()
    if not row:
        raise LookupError(f"未找到模型服务节点: {endpoint_id}")
    new_state = not bool(row["enabled"])
    if not new_state:
        other_enabled = conn.execute(
            "SELECT count(*) AS n FROM model_endpoints WHERE enabled = true AND endpoint_id <> %s",
            (endpoint_id,),
        ).fetchone()["n"]
        if other_enabled == 0:
            raise ValueError("至少需要保留 1 个启用的模型服务节点")
    conn.execute(
        """
        UPDATE model_endpoints
           SET enabled = %s, updated_by = %s, updated_at = clock_timestamp()
         WHERE endpoint_id = %s
        """,
        (new_state, actor, endpoint_id),
    )
    return load_model_settings(conn, include_secret=False)


def delete_model_endpoint(conn, endpoint_id: str) -> dict:
    rows = conn.execute(
        "SELECT endpoint_id, enabled FROM model_endpoints ORDER BY ordinal ASC"
    ).fetchall()
    if not any(r["endpoint_id"] == endpoint_id for r in rows):
        raise LookupError(f"未找到模型服务节点: {endpoint_id}")
    if len(rows) <= 1:
        raise ValueError("至少需要保留 1 个模型服务节点")
    target = next(r for r in rows if r["endpoint_id"] == endpoint_id)
    if target["enabled"] and sum(1 for r in rows if r["enabled"]) <= 1:
        raise ValueError("至少需要保留 1 个启用的模型服务节点")
    conn.execute("DELETE FROM model_endpoints WHERE endpoint_id = %s", (endpoint_id,))
    _normalize_endpoint_ordinals(conn)
    return load_model_settings(conn, include_secret=False)


def save_model_settings(
    conn,
    *,
    provider_base_url: str,
    api_key: str,
    model: str,
    proxy_url: str = "",
    timeout_seconds: int,
    max_budget_usd: float,
    worker_concurrency: int = DEFAULT_WORKER_CONCURRENCY,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    auto_refine_rounds: int = DEFAULT_AUTO_REFINE_ROUNDS,
    extract_mode: str | None = None,
    expected_version: int,
    actor: str,
) -> dict:
    url, model_name, proxy = _validate_endpoint_fields(
        provider_base_url=provider_base_url, model=model, proxy_url=proxy_url
    )
    if not 10 <= timeout_seconds <= 1800:
        raise ValueError("超时时间须在 10 到 1800 秒之间")
    if not 0.05 <= max_budget_usd <= 20:
        raise ValueError("单次预算须在 0.05 到 20 USD 之间")
    if not MIN_WORKER_CONCURRENCY <= int(worker_concurrency) <= MAX_WORKER_CONCURRENCY:
        raise ValueError(
            f"并发任务数须在 {MIN_WORKER_CONCURRENCY} 到 {MAX_WORKER_CONCURRENCY} 之间"
        )
    if not MIN_MAX_ATTEMPTS <= int(max_attempts) <= MAX_MAX_ATTEMPTS:
        raise ValueError(f"最大尝试次数须在 {MIN_MAX_ATTEMPTS} 到 {MAX_MAX_ATTEMPTS} 之间")
    if not MIN_AUTO_REFINE_ROUNDS <= int(auto_refine_rounds) <= MAX_AUTO_REFINE_ROUNDS:
        raise ValueError(
            f"自动修复轮数须在 {MIN_AUTO_REFINE_ROUNDS} 到 {MAX_AUTO_REFINE_ROUNDS} 之间"
        )
    validated_mode = _validate_extract_mode(extract_mode)

    cipher_param = (
        _fernet(conn).encrypt(api_key.strip().encode("utf-8")) if api_key.strip() else None
    )
    set_clauses = [
        "provider_base_url = %s",
        "model = %s",
        "proxy_url = %s",
        "timeout_seconds = %s",
        "max_budget_usd = %s",
        "worker_concurrency = %s",
        "max_attempts = %s",
        "auto_refine_rounds = %s",
        "version = version + 1",
        "updated_by = %s",
        "updated_at = clock_timestamp()",
    ]
    params: list = [
        url,
        model_name,
        proxy,
        timeout_seconds,
        max_budget_usd,
        int(worker_concurrency),
        int(max_attempts),
        int(auto_refine_rounds),
        actor,
    ]
    if cipher_param is not None:
        set_clauses.insert(1, "api_key_ciphertext = %s")
        params.insert(1, cipher_param)
    if validated_mode is not None:
        set_clauses.append("extract_mode = %s")
        params.append(validated_mode)
    else:
        set_clauses.append("extract_mode = COALESCE(NULLIF(extract_mode, ''), 'staged')")
    params.append(expected_version)

    cur = conn.execute(
        f"""
        UPDATE model_settings
           SET {", ".join(set_clauses)}
         WHERE singleton = true AND version = %s
        """,
        tuple(params),
    )
    if cur.rowcount != 1:
        raise ValueError("配置版本冲突，请刷新页面后重试")

    first_ep = conn.execute(
        "SELECT endpoint_id FROM model_endpoints ORDER BY enabled DESC, ordinal ASC, endpoint_id ASC LIMIT 1"
    ).fetchone()
    if first_ep:
        if cipher_param is not None:
            conn.execute(
                """
                UPDATE model_endpoints
                   SET provider_base_url = %s, api_key_ciphertext = %s, model = %s,
                       proxy_url = %s, updated_by = %s, updated_at = clock_timestamp()
                 WHERE endpoint_id = %s
                """,
                (url, cipher_param, model_name, proxy, actor, first_ep["endpoint_id"]),
            )
        else:
            conn.execute(
                """
                UPDATE model_endpoints
                   SET provider_base_url = %s, model = %s, proxy_url = %s,
                       updated_by = %s, updated_at = clock_timestamp()
                 WHERE endpoint_id = %s
                """,
                (url, model_name, proxy, actor, first_ep["endpoint_id"]),
            )
    return load_model_settings(conn, include_secret=False)


def list_domains(conn) -> list[dict]:
    return conn.execute("SELECT * FROM domains ORDER BY created_at ASC, domain_code ASC").fetchall()


def get_domain(conn, domain_code: str) -> dict:
    row = conn.execute("SELECT * FROM domains WHERE domain_code = %s", (domain_code,)).fetchone()
    if not row:
        raise LookupError(f"未找到领域: {domain_code}")
    return row


def parse_metric_tokens(metrics_text: str) -> set[str]:
    """Parse a domain's standard_metrics text into a normalized set of metric names."""
    tokens: set[str] = set()
    for raw in re.split(r"[、,；;\n]+", metrics_text or ""):
        stripped = re.sub(r"[（(][^）)]*[）)]", "", raw).strip()
        if not stripped:
            continue
        norm = humanize_metric(stripped)
        if norm:
            tokens.add(norm)
    return tokens


def check_domain_metric_overlap(
    conn,
    standard_metrics: str,
    *,
    exclude_domain_code: str = "",
    allow_overlap: bool = False,
) -> None:
    """Reject creating/updating a domain whose metrics overlap >=70% symmetrically unless overridden."""
    if allow_overlap:
        return
    cand = parse_metric_tokens(standard_metrics)
    if len(cand) < 3:
        return
    rows = conn.execute("SELECT domain_code, name, standard_metrics FROM domains").fetchall()
    excl = exclude_domain_code.strip().lower()
    for row in rows:
        if excl and row["domain_code"] == excl:
            continue
        existing = parse_metric_tokens(row.get("standard_metrics") or "")
        if len(existing) < 3:
            continue
        overlap = len(cand & existing) / min(len(cand), len(existing))
        if overlap >= 0.70:
            raise ValueError(
                f"标准指标与现有领域「{row['name']}」({row['domain_code']}) 对称重合度达 {overlap:.0%}，"
                "违反「同台竞技原则」：相同服役测试指标体系应作为工艺路线合并至现有领域的配方要素（formulation_slots）；"
                "若服役场景确实不同，请勾选「确认服役场景不同，允许与现有领域指标重合 ≥70%」后重试。"
            )


def create_domain(
    conn,
    domain_code: str,
    name: str,
    description: str = "",
    focus_hints: str = "",
    standard_metrics: str = "",
    formulation_slots: str = "",
    domain_group: str = "",
    authority_ref: str = "",
    domain_rules: str = "",
    *,
    allow_overlap: bool = False,
) -> dict:
    code = domain_code.strip().lower()
    if not code or not all(c.isalnum() or c in ("-", "_") for c in code):
        raise ValueError("领域编码仅允许字母、数字、中划线或下划线")
    if not name.strip():
        raise ValueError("领域名称必填")
    check_domain_metric_overlap(
        conn, standard_metrics, exclude_domain_code=code, allow_overlap=allow_overlap
    )
    conn.execute(
        """
        INSERT INTO domains (
            domain_code, name, domain_group, authority_ref,
            description, focus_hints, standard_metrics, formulation_slots, domain_rules
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            code,
            name.strip(),
            domain_group.strip(),
            authority_ref.strip(),
            description.strip(),
            focus_hints.strip(),
            standard_metrics.strip(),
            formulation_slots.strip(),
            domain_rules.strip(),
        ),
    )
    return get_domain(conn, code)


def update_domain(
    conn,
    domain_code: str,
    name: str,
    description: str = "",
    focus_hints: str = "",
    standard_metrics: str = "",
    formulation_slots: str = "",
    domain_group: str = "",
    authority_ref: str = "",
    domain_rules: str = "",
    *,
    allow_overlap: bool = False,
) -> dict:
    code = domain_code.strip().lower()
    if not name.strip():
        raise ValueError("领域名称必填")
    check_domain_metric_overlap(
        conn, standard_metrics, exclude_domain_code=code, allow_overlap=allow_overlap
    )
    cur = conn.execute(
        """
        UPDATE domains
           SET name = %s,
               domain_group = %s,
               authority_ref = %s,
               description = %s,
               focus_hints = %s,
               standard_metrics = %s,
               formulation_slots = %s,
               domain_rules = %s
         WHERE domain_code = %s
        """,
        (
            name.strip(),
            domain_group.strip(),
            authority_ref.strip(),
            description.strip(),
            focus_hints.strip(),
            standard_metrics.strip(),
            formulation_slots.strip(),
            domain_rules.strip(),
            code,
        ),
    )
    if cur.rowcount != 1:
        raise LookupError(f"未找到领域: {code}")
    return get_domain(conn, code)


def list_domains_by_codes(conn, codes: list[str] | tuple[str, ...]) -> list[dict]:
    """Return existing domains matching codes in input order, silently ignoring deleted/missing codes."""
    cleaned = [str(c).strip() for c in codes if str(c).strip()]
    if not cleaned:
        return []
    rows = conn.execute(
        "SELECT * FROM domains WHERE domain_code = ANY(%s)",
        (cleaned,),
    ).fetchall()
    by_code = {r["domain_code"]: r for r in rows}
    ordered: list[dict] = []
    seen: set[str] = set()
    for code in cleaned:
        if code not in seen and code in by_code:
            seen.add(code)
            ordered.append(by_code[code])
    return ordered


def enqueue_run(
    conn,
    target_kind: str,
    target_id: str,
    expected_revision: int,
    actor: str,
    instruction: str = "",
    run_options: dict | None = None,
) -> str:
    run_id = f"run-{uuid4().hex[:12]}"
    conn.execute(
        """
        INSERT INTO agent_runs (run_id, target_kind, target_id, expected_revision, instruction, run_options, state, created_by)
        VALUES (%s, %s, %s, %s, %s, %s, 'queued', %s)
        """,
        (
            run_id,
            target_kind,
            target_id,
            expected_revision,
            instruction,
            Jsonb(run_options or {}),
            actor,
        ),
    )
    return run_id


def create_material(
    conn,
    *,
    domain_code: str,
    material_type: str,
    origin_kind: str,
    title: str,
    source_uri: str,
    file_name: str,
    file_sha256: str,
    file_bytes: bytes | None,
    parsed_markdown: str,
    created_by: str,
    origin_task_id: str | None = None,
    material_id: str | None = None,
    status: str = "running",
    reference_payload: dict | None = None,
    three_layer_draft: dict | None = None,
    audit_report: dict | None = None,
    confirmed_by: str | None = None,
) -> dict:
    mid = material_id or f"mat-{uuid4().hex[:10]}"
    clean_bytes = bytes(file_bytes) if file_bytes else None
    conn.execute(
        """
        INSERT INTO materials (
            material_id, domain_code, material_type, origin_kind, origin_task_id,
            title, source_uri, file_name, file_sha256, file_bytes,
            parsed_markdown, three_layer_draft, audit_report, reference_payload,
            status, confirmed_by, confirmed_at, created_by
        )
        VALUES (
            %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s,
            %s, %s, %s, %s,
            %s, %s, CASE WHEN %s::text IS NOT NULL THEN clock_timestamp() ELSE NULL END, %s
        )
        """,
        (
            mid,
            domain_code,
            material_type,
            origin_kind,
            origin_task_id,
            title.strip(),
            source_uri,
            file_name,
            file_sha256,
            clean_bytes,
            parsed_markdown,
            Jsonb(three_layer_draft) if three_layer_draft is not None else None,
            Jsonb(audit_report) if audit_report is not None else None,
            Jsonb(reference_payload) if reference_payload is not None else None,
            status,
            confirmed_by,
            confirmed_by,
            created_by,
        ),
    )
    conn.execute(
        """
        INSERT INTO material_domains (material_id, domain_code, is_primary, added_by)
        VALUES (%s, %s, true, %s)
        ON CONFLICT (material_id, domain_code) DO UPDATE SET is_primary = true
        """,
        (mid, domain_code, created_by),
    )
    return get_material(conn, mid)


def _hydrate_material_domains(conn, rows: list[dict]) -> None:
    """Batch-attach ordered domain_codes, domain_names, and material_domains without JOIN row inflation."""
    if not rows:
        return
    mids = list(dict.fromkeys(r["material_id"] for r in rows if r.get("material_id")))
    if not mids:
        return
    md_rows = conn.execute(
        """
        SELECT md.material_id, md.domain_code, d.name AS domain_name,
               md.is_primary, md.added_by, md.added_at
          FROM material_domains md
          JOIN domains d ON d.domain_code = md.domain_code
         WHERE md.material_id = ANY(%s)
         ORDER BY md.is_primary DESC, md.added_at ASC, md.domain_code ASC
        """,
        (mids,),
    ).fetchall()
    by_mid: dict[str, list[dict]] = {}
    for mr in md_rows:
        by_mid.setdefault(mr["material_id"], []).append(mr)
    for row in rows:
        mid = row.get("material_id", "")
        entries = by_mid.get(mid)
        if entries:
            row["domain_codes"] = [e["domain_code"] for e in entries]
            row["domain_names"] = [e["domain_name"] for e in entries]
            row["material_domains"] = entries
        else:
            code = row.get("domain_code", "")
            name = row.get("domain_name", "")
            row["domain_codes"] = [code] if code else []
            row["domain_names"] = [name] if name else []
            row["material_domains"] = []


def find_active_material_by_sha(conn, file_sha256: str) -> dict | None:
    """Look up a non-deleted material globally by its file SHA-256."""
    sha = (file_sha256 or "").strip()
    if not sha:
        return None
    row = conn.execute(
        """
        SELECT m.material_id, m.domain_code, d.name AS domain_name,
               m.title, m.file_name, m.file_sha256, m.status, m.revision
          FROM materials m
          JOIN domains d ON d.domain_code = m.domain_code
         WHERE m.file_sha256 = %s AND m.status <> 'deleted'
         LIMIT 1
        """,
        (sha,),
    ).fetchone()
    if not row:
        return None
    _hydrate_material_domains(conn, [row])
    return row


def list_material_domains(conn, material_id: str) -> list[dict]:
    """Return ordered domain associations for a material (primary domain first)."""
    exists = conn.execute(
        "SELECT 1 FROM materials WHERE material_id = %s",
        (material_id,),
    ).fetchone()
    if not exists:
        raise LookupError(f"未找到素材: {material_id}")
    return conn.execute(
        """
        SELECT md.material_id, md.domain_code, d.name AS domain_name,
               md.is_primary, md.added_by, md.added_at
          FROM material_domains md
          JOIN domains d ON d.domain_code = md.domain_code
         WHERE md.material_id = %s
         ORDER BY md.is_primary DESC, md.added_at ASC, md.domain_code ASC
        """,
        (material_id,),
    ).fetchall()


def attach_material_domain(conn, material_id: str, domain_code: str, actor: str = "system") -> bool:
    """Attach an existing material to an additional domain. Returns True if newly linked."""
    mat = conn.execute(
        "SELECT material_id, domain_code, status FROM materials WHERE material_id = %s",
        (material_id,),
    ).fetchone()
    if not mat:
        raise LookupError(f"未找到素材: {material_id}")
    if mat["status"] == "deleted":
        raise ValueError("已删除素材请先恢复后再变更关联领域")
    code = domain_code.strip()
    get_domain(conn, code)
    cur = conn.execute(
        """
        INSERT INTO material_domains (material_id, domain_code, is_primary, added_by)
        VALUES (%s, %s, false, %s)
        ON CONFLICT (material_id, domain_code) DO NOTHING
        """,
        (material_id, code, (actor or "system").strip() or "system"),
    )
    return cur.rowcount > 0


def detach_material_domain(conn, material_id: str, domain_code: str) -> bool:
    """Detach a non-primary domain from a material. Rejects removing the primary domain."""
    mat = conn.execute(
        "SELECT material_id, domain_code FROM materials WHERE material_id = %s",
        (material_id,),
    ).fetchone()
    if not mat:
        raise LookupError(f"未找到素材: {material_id}")
    code = domain_code.strip()
    if not code:
        raise ValueError("请指定要移除的材料领域")
    existing = conn.execute(
        """
        SELECT is_primary FROM material_domains
         WHERE material_id = %s AND domain_code = %s
        """,
        (material_id, code),
    ).fetchone()
    if code == mat["domain_code"] or (existing and existing["is_primary"]):
        raise ValueError("不能移除素材的主领域")
    if not existing:
        return False
    cur = conn.execute(
        """
        DELETE FROM material_domains
         WHERE material_id = %s AND domain_code = %s AND is_primary = false
        """,
        (material_id, code),
    )
    return cur.rowcount > 0


def get_material(conn, material_id: str, *, include_bytes: bool = False) -> dict:
    bytes_col = "m.file_bytes," if include_bytes else ""
    row = conn.execute(
        f"""
        SELECT m.material_id, m.domain_code, d.name AS domain_name, m.material_type,
               m.origin_kind, m.origin_task_id, m.title, m.source_uri, m.file_name,
               m.file_sha256, {bytes_col} m.parsed_markdown, m.three_layer_draft,
               m.audit_report, m.reference_payload, m.status, m.pre_delete_status,
               m.deleted_by, m.deleted_at, m.error_message, m.revision,
               m.confirmed_by, m.confirmed_at, m.created_by, m.created_at, m.updated_at,
               (m.file_bytes IS NOT NULL) AS has_file,
               (m.file_bytes IS NOT NULL AND (
                   lower(m.file_name) LIKE '%%.pdf'
                   OR substring(m.file_bytes from 1 for 5) = '\\x255044462d'::bytea
               )) AS is_pdf
          FROM materials m
          JOIN domains d ON d.domain_code = m.domain_code
         WHERE m.material_id = %s
        """,
        (material_id,),
    ).fetchone()
    if not row:
        raise LookupError(f"未找到素材: {material_id}")
    _hydrate_material_domains(conn, [row])
    return row


def get_material_file_meta(conn, material_id: str) -> dict:
    """Fetch only file metadata for ETag/304 checks without loading file_bytes or JSONB drafts."""
    row = conn.execute(
        """
        SELECT material_id, file_name, file_sha256, (file_bytes IS NOT NULL) AS has_file
          FROM materials
         WHERE material_id = %s
        """,
        (material_id,),
    ).fetchone()
    if not row:
        raise LookupError(f"未找到素材: {material_id}")
    return row


def _material_filter_clauses(
    *, domain_code: str = "", material_type: str = "", status: str = "", query: str = ""
) -> tuple[list[str], list[object]]:
    clauses = ["1=1"]
    params: list[object] = []
    if domain_code:
        clauses.append(
            "EXISTS (SELECT 1 FROM material_domains md "
            "WHERE md.material_id = m.material_id AND md.domain_code = %s)"
        )
        params.append(domain_code)
    if material_type:
        clauses.append("m.material_type = %s")
        params.append(material_type)
    if status:
        clauses.append("m.status = %s")
        params.append(status)
    else:
        clauses.append("m.status <> 'deleted'")
    q = query.strip()
    if q:
        like = f"%{q}%"
        clauses.append(
            "(m.title ILIKE %s OR m.file_name ILIKE %s OR m.parsed_markdown ILIKE %s OR COALESCE(m.three_layer_draft->>'abstract_zh', '') ILIKE %s OR COALESCE(m.three_layer_draft->'source_meta'->>'doi', '') ILIKE %s OR COALESCE(m.three_layer_draft->'source_meta'->>'original_title', '') ILIKE %s)"
        )
        params.extend([like, like, like, like, like, like])
    return clauses, params


def list_materials_page(
    conn,
    *,
    domain_code: str = "",
    material_type: str = "",
    status: str = "",
    query: str = "",
    page: int = 1,
    per_page: int = 24,
) -> dict:
    """Return a paginated slice of materials without loading full three_layer_draft JSONB."""
    clauses, params = _material_filter_clauses(
        domain_code=domain_code,
        material_type=material_type,
        status=status,
        query=query,
    )
    where_sql = " AND ".join(clauses)
    total = int(
        conn.execute(f"SELECT COUNT(*) AS n FROM materials m WHERE {where_sql}", params).fetchone()[
            "n"
        ]
    )
    safe_per_page = max(1, int(per_page))
    total_pages = max(1, (total + safe_per_page - 1) // safe_per_page)
    safe_page = min(max(1, int(page)), total_pages)
    offset = (safe_page - 1) * safe_per_page

    sql = f"""
        SELECT m.material_id, m.domain_code, d.name AS domain_name, m.material_type,
               m.origin_kind, m.origin_task_id, m.title, m.file_name, m.source_uri,
               (m.file_bytes IS NOT NULL) AS has_file,
               m.status, m.pre_delete_status, m.deleted_by, m.deleted_at,
               m.revision, m.audit_report,
               (m.three_layer_draft IS NOT NULL) AS has_draft,
               CASE WHEN jsonb_typeof(m.three_layer_draft->'measurements') = 'array'
                    THEN jsonb_array_length(m.three_layer_draft->'measurements')
                    ELSE 0 END AS measurement_count,
               CASE WHEN jsonb_typeof(m.three_layer_draft->'findings') = 'array'
                    THEN jsonb_array_length(m.three_layer_draft->'findings')
                    ELSE 0 END AS finding_count,
               m.confirmed_by, m.confirmed_at, m.created_by, m.created_at, m.updated_at
          FROM materials m
          JOIN domains d ON d.domain_code = m.domain_code
         WHERE {where_sql}
         ORDER BY m.updated_at DESC, m.created_at DESC
         LIMIT %s OFFSET %s
    """
    items = conn.execute(sql, [*params, safe_per_page, offset]).fetchall()
    _hydrate_material_domains(conn, items)
    return {
        "items": items,
        "total": total,
        "page": safe_page,
        "per_page": safe_per_page,
        "total_pages": total_pages,
    }


def soft_delete_material(conn, material_id: str, *, actor: str) -> dict:
    """Soft-delete a material so it disappears from default lists, library views, and R&D context."""
    mat = get_material(conn, material_id)
    if mat["status"] == "running":
        raise ValueError("Agent 正在运行中，请等待完成后再删除")
    if mat["status"] == "deleted":
        return mat
    conn.execute(
        """
        UPDATE materials
           SET pre_delete_status = status,
               status = 'deleted',
               deleted_by = %s,
               deleted_at = clock_timestamp(),
               revision = revision + 1,
               updated_at = clock_timestamp()
         WHERE material_id = %s
        """,
        (actor, material_id),
    )
    return get_material(conn, material_id)


def restore_material(conn, material_id: str, *, actor: str) -> dict:
    """Restore a soft-deleted material back to its pre-delete status."""
    mat = get_material(conn, material_id)
    if mat["status"] != "deleted":
        raise ValueError("仅已删除状态的素材可执行恢复")
    sha = str(mat.get("file_sha256") or "").strip()
    if sha:
        conflict = find_active_material_by_sha(conn, sha)
        if conflict and conflict["material_id"] != material_id:
            raise ValueError(
                f"无法恢复：相同内容的活跃素材已存在（「{conflict['title']}」/ {conflict['material_id']}），"
                "请直接为现有素材添加关联领域，或先删除冲突素材后再恢复。"
            )
    prev = mat.get("pre_delete_status") or ""
    has_draft = isinstance(mat.get("three_layer_draft"), dict)
    if prev in ("confirmed", "waiting_human", "failed", "draft"):
        target = "waiting_human" if (prev == "confirmed" and not has_draft) else prev
    else:
        target = "waiting_human" if has_draft else "draft"
    conn.execute(
        """
        UPDATE materials
           SET status = %s,
               pre_delete_status = NULL,
               deleted_by = NULL,
               deleted_at = NULL,
               revision = revision + 1,
               updated_at = clock_timestamp()
         WHERE material_id = %s
        """,
        (target, material_id),
    )
    return get_material(conn, material_id)


def latest_run(conn, target_kind: str, target_id: str) -> dict | None:
    return conn.execute(
        """
        SELECT * FROM agent_runs
         WHERE target_kind = %s AND target_id = %s
         ORDER BY started_at DESC NULLS LAST, run_id DESC
         LIMIT 1
        """,
        (target_kind, target_id),
    ).fetchone()


def list_confirmed_domain_materials(conn, domain_code: str) -> list[dict]:
    rows = conn.execute(
        """
        SELECT m.material_id, m.domain_code, d.name AS domain_name,
               m.material_type, m.title, m.three_layer_draft
          FROM materials m
          JOIN domains d ON d.domain_code = m.domain_code
         WHERE m.status = 'confirmed'
           AND m.three_layer_draft IS NOT NULL
           AND EXISTS (
               SELECT 1 FROM material_domains md
                WHERE md.material_id = m.material_id AND md.domain_code = %s
           )
         ORDER BY m.confirmed_at DESC NULLS LAST, m.updated_at DESC
        """,
        (domain_code,),
    ).fetchall()
    _hydrate_material_domains(conn, rows)
    return rows


def list_confirmed_materials_for_domains(
    conn,
    primary_domain_code: str,
    reference_domains: list[str] | tuple[str, ...] | None = None,
) -> list[dict]:
    """Return confirmed materials across primary + reference domains, strictly deduplicated by material_id."""
    primary = primary_domain_code.strip()
    refs = [
        str(c).strip()
        for c in (reference_domains or [])
        if str(c).strip() and str(c).strip() != primary
    ]
    target_domains = list(dict.fromkeys([primary, *refs]))
    rows = conn.execute(
        """
        SELECT m.material_id, m.domain_code, d.name AS domain_name,
               m.material_type, m.title, m.three_layer_draft,
               EXISTS (
                   SELECT 1 FROM material_domains mdp
                    WHERE mdp.material_id = m.material_id
                      AND mdp.domain_code = %s
               ) AS is_primary_domain
          FROM materials m
          JOIN domains d ON d.domain_code = m.domain_code
         WHERE m.status = 'confirmed'
           AND m.three_layer_draft IS NOT NULL
           AND EXISTS (
               SELECT 1 FROM material_domains md
                WHERE md.material_id = m.material_id
                  AND md.domain_code = ANY(%s)
           )
         ORDER BY is_primary_domain DESC, m.confirmed_at DESC NULLS LAST, m.updated_at DESC
        """,
        (primary, target_domains),
    ).fetchall()
    _hydrate_material_domains(conn, rows)
    for r in rows:
        r["is_primary_domain"] = bool(r.get("is_primary_domain"))
    return rows


def _confirmed_materials(
    conn, *, domain_code: str = "", material_type: str = "", view: str = "all"
) -> list[dict]:
    clauses = ["m.status = 'confirmed'", "m.three_layer_draft IS NOT NULL"]
    params: list[object] = []
    if domain_code:
        clauses.append(
            "EXISTS (SELECT 1 FROM material_domains md "
            "WHERE md.material_id = m.material_id AND md.domain_code = %s)"
        )
        params.append(domain_code)
    if material_type:
        clauses.append("m.material_type = %s")
        params.append(material_type)
    if view == "measurements":
        extra_cols = """
               m.three_layer_draft->'study_units' AS study_units,
               m.three_layer_draft->'locators' AS locators,
               m.three_layer_draft->'test_systems' AS test_systems,
               m.three_layer_draft->'measurements' AS measurements,
               CASE WHEN jsonb_typeof(m.three_layer_draft->'findings') = 'array'
                    THEN jsonb_array_length(m.three_layer_draft->'findings')
                    ELSE 0 END AS findings_count,
               CASE WHEN jsonb_typeof(m.three_layer_draft->'observations') = 'array'
                    THEN jsonb_array_length(m.three_layer_draft->'observations')
                    ELSE 0 END AS observations_count
        """
    elif view == "findings":
        extra_cols = """
               m.three_layer_draft->'study_units' AS study_units,
               m.three_layer_draft->'locators' AS locators,
               m.three_layer_draft->'findings' AS findings,
               CASE WHEN jsonb_typeof(m.three_layer_draft->'measurements') = 'array'
                    THEN jsonb_array_length(m.three_layer_draft->'measurements')
                    ELSE 0 END AS measurements_count,
               CASE WHEN jsonb_typeof(m.three_layer_draft->'observations') = 'array'
                    THEN jsonb_array_length(m.three_layer_draft->'observations')
                    ELSE 0 END AS observations_count
        """
    elif view == "observations":
        extra_cols = """
               m.three_layer_draft->'study_units' AS study_units,
               m.three_layer_draft->'locators' AS locators,
               m.three_layer_draft->'test_systems' AS test_systems,
               m.three_layer_draft->'observations' AS observations,
               CASE WHEN jsonb_typeof(m.three_layer_draft->'measurements') = 'array'
                    THEN jsonb_array_length(m.three_layer_draft->'measurements')
                    ELSE 0 END AS measurements_count,
               CASE WHEN jsonb_typeof(m.three_layer_draft->'findings') = 'array'
                    THEN jsonb_array_length(m.three_layer_draft->'findings')
                    ELSE 0 END AS findings_count
        """
    else:
        extra_cols = """
               m.three_layer_draft
        """
    rows = conn.execute(
        f"""
        SELECT m.material_id, m.domain_code, d.name AS domain_name, m.material_type,
               m.title, m.confirmed_by, m.confirmed_at,
               {extra_cols}
          FROM materials m
          JOIN domains d ON d.domain_code = m.domain_code
         WHERE {" AND ".join(clauses)}
         ORDER BY m.confirmed_at DESC NULLS LAST, m.updated_at DESC
        """,
        params,
    ).fetchall()
    _hydrate_material_domains(conn, rows)
    return rows


_LIBRARY_PROJ_CACHE: OrderedDict[tuple, dict] = OrderedDict()
_LIBRARY_PROJ_LOCK = threading.Lock()
_LIBRARY_PROJ_CACHE_MAX = 16


def _library_cache_watermark(conn) -> tuple:
    row = conn.execute(
        """
        SELECT
            (SELECT COUNT(*) FROM materials WHERE status = 'confirmed' AND three_layer_draft IS NOT NULL) AS cnt,
            (SELECT COALESCE(MAX(updated_at), to_timestamp(0)) FROM materials WHERE status = 'confirmed' AND three_layer_draft IS NOT NULL) AS max_u,
            (SELECT COALESCE(SUM(revision), 0) FROM materials WHERE status = 'confirmed' AND three_layer_draft IS NOT NULL) AS sum_rev,
            (SELECT COALESCE(string_agg(domain_code || ':' || name, ',' ORDER BY domain_code), '') FROM domains) AS doms,
            (SELECT COUNT(*) FROM material_domains) AS md_cnt,
            (SELECT COALESCE(MAX(added_at), to_timestamp(0)) FROM material_domains) AS md_max_at,
            (SELECT md5(COALESCE(string_agg(material_id || ':' || domain_code, ',' ORDER BY material_id, domain_code), '')) FROM material_domains) AS md_sig
        """
    ).fetchone()
    return (
        int(row["cnt"]),
        row["max_u"],
        int(row["sum_rev"]),
        str(row["doms"]),
        int(row["md_cnt"]),
        row["md_max_at"],
        str(row["md_sig"]),
    )


def _build_library_base_projection(
    conn, *, domain_code: str = "", material_type: str = "", view: str = "all"
) -> dict:
    rows = _confirmed_materials(
        conn, domain_code=domain_code, material_type=material_type, view=view
    )
    metric_counts: Counter[str] = Counter()
    route_counts: Counter[str] = Counter()
    measurement_rows: list[dict] = []
    measurement_haystacks: list[str] = []
    finding_rows: list[dict] = []
    finding_haystacks: list[str] = []
    observation_rows: list[dict] = []
    observation_haystacks: list[str] = []
    total_measurements = 0
    total_findings = 0
    total_observations = 0

    for row in rows:
        draft = row.get("three_layer_draft") or {}
        raw_units = row["study_units"] if view != "all" else draft.get("study_units")
        raw_locators = row["locators"] if view != "all" else draft.get("locators")
        raw_test_systems = row.get("test_systems") if view != "all" else draft.get("test_systems")
        test_systems: dict[str, str] = {}
        for ts in raw_test_systems or []:
            if isinstance(ts, dict) and ts.get("system_id"):
                ts_id = str(ts["system_id"]).strip()
                ts_name = str(ts.get("name") or ts_id).strip()
                if ts_id:
                    test_systems[ts_id] = ts_name
        units: dict[str, dict] = {}
        samples: dict[str, dict] = {}
        for u in raw_units or []:
            if isinstance(u, dict) and u.get("unit_id"):
                units[u["unit_id"]] = u
                for s in u.get("samples", []):
                    if isinstance(s, dict) and s.get("sample_id"):
                        sid = s["sample_id"]
                        prev = samples.get(sid)
                        if prev is None:
                            samples[sid] = dict(s)
                        else:
                            merged = dict(prev)
                            if len(str(s.get("composition") or "")) > len(
                                str(prev.get("composition") or "")
                            ):
                                merged["composition"] = s.get("composition", "")
                            for opt_k in ("process_route", "material_family", "sample_type"):
                                if not merged.get(opt_k) and s.get(opt_k):
                                    merged[opt_k] = s[opt_k]
                            if not merged.get("ingredients") and s.get("ingredients"):
                                merged["ingredients"] = s["ingredients"]
                            if not merged.get("process_params") and s.get("process_params"):
                                merged["process_params"] = s["process_params"]
                            samples[sid] = merged
        locators = {
            loc["locator_id"]: loc
            for loc in (raw_locators or [])
            if isinstance(loc, dict) and loc.get("locator_id")
        }

        if view in ("all", "measurements"):
            raw_measurements = row["measurements"] if view != "all" else draft.get("measurements")
            for m in raw_measurements or []:
                if not isinstance(m, dict):
                    continue
                total_measurements += 1
                clean_metric, extracted_unit = strip_metric_unit_parens(
                    str(m.get("metric", "")).strip()
                )
                metric_name = humanize_metric(clean_metric)
                if metric_name:
                    metric_counts[metric_name] += 1
                unit_text = str(m.get("unit", "")).strip() or extracted_unit
                data_origin = infer_data_origin(m)
                m_obj = str(m.get("measurement_object") or "").strip()
                m_basis = str(m.get("measurement_basis") or "").strip()
                m_dir = str(m.get("metric_direction") or "").strip() or infer_metric_direction(
                    metric_name
                )
                is_approx = bool(m.get("is_approx"))
                ts_id = str(m.get("test_system_id") or "").strip()
                ts_name = test_systems.get(ts_id, ts_id) if ts_id else ""
                unit = units.get(m.get("unit_id"), {})
                sample = samples.get(m.get("sample_id"), {})
                sample_route = str(sample.get("process_route") or "").strip()
                sample_family = str(sample.get("material_family") or "").strip()
                sample_type = str(sample.get("sample_type") or "").strip()
                sample_ingredients = [
                    ing
                    for ing in (sample.get("ingredients") or [])
                    if isinstance(ing, dict) and str(ing.get("name") or "").strip()
                ]
                sample_process_params = [
                    pp
                    for pp in (sample.get("process_params") or [])
                    if isinstance(pp, dict) and str(pp.get("param") or "").strip()
                ]
                if sample_route:
                    route_counts[sample_route] += 1
                cond_text = humanize_conditions(str(m.get("conditions", "")))
                role_text = humanize_role(str(sample.get("role", "")))
                ing_tokens = [
                    " ".join(
                        str(ing.get(k) or "")
                        for k in ("role", "name", "grade", "amount_text", "unit")
                    )
                    for ing in sample_ingredients
                ]
                prop_tokens = [
                    " ".join(str(prop_item.get(k) or "") for k in ("prop", "value_text", "unit"))
                    for ing in sample_ingredients
                    for prop_item in (ing.get("properties") or [])
                    if isinstance(prop_item, dict)
                ]
                pp_tokens = [
                    " ".join(str(pp.get(k) or "") for k in ("stage", "param", "value_text", "unit"))
                    for pp in sample_process_params
                ]
                haystack = " ".join(
                    [
                        row["title"],
                        metric_name,
                        str(m.get("value_text", "")),
                        unit_text,
                        str(m.get("uncertainty") or ""),
                        str(m.get("replicates") or ""),
                        cond_text,
                        str(m.get("baseline_delta", "")),
                        DATA_ORIGIN_LABELS.get(data_origin, ""),
                        MEASUREMENT_OBJECT_LABELS.get(m_obj, ""),
                        m_basis,
                        ts_name,
                        str(sample.get("name", "")),
                        sample_route,
                        sample_family,
                        str(sample.get("composition", "")),
                        *ing_tokens,
                        *prop_tokens,
                        *pp_tokens,
                        str(unit.get("question", "")),
                    ]
                ).lower()
                pages = sorted(
                    {locators[lid]["page"] for lid in m.get("locator_ids", []) if lid in locators}
                )
                measurement_haystacks.append(haystack)
                measurement_rows.append(
                    {
                        "material_id": row["material_id"],
                        "material_title": row["title"],
                        "material_type": row["material_type"],
                        "domain_code": row["domain_code"],
                        "domain_name": row["domain_name"],
                        "domain_codes": list(row.get("domain_codes") or [row["domain_code"]]),
                        "domain_names": list(row.get("domain_names") or [row["domain_name"]]),
                        "unit_question": unit.get("question", ""),
                        "sample_name": sample.get("name", m.get("sample_id", "")),
                        "sample_role": role_text,
                        "sample_type": sample_type,
                        "sample_process_route": sample_route,
                        "sample_material_family": sample_family,
                        "sample_composition": sample.get("composition", ""),
                        "sample_ingredients": sample_ingredients,
                        "sample_process_params": sample_process_params,
                        "measurement_id": m.get("measurement_id", ""),
                        "metric": metric_name,
                        "value_text": m.get("value_text", ""),
                        "unit": unit_text,
                        "uncertainty": str(m.get("uncertainty") or "").strip(),
                        "replicates": str(m.get("replicates") or "").strip(),
                        "data_origin": data_origin,
                        "measurement_object": m_obj,
                        "measurement_basis": m_basis,
                        "metric_direction": m_dir,
                        "is_approx": is_approx,
                        "test_system_id": ts_id,
                        "test_system_name": ts_name,
                        "baseline_delta": m.get("baseline_delta", ""),
                        "conditions": cond_text,
                        "pages": pages,
                    }
                )
        else:
            total_measurements += int(row.get("measurements_count") or 0)

        if view in ("all", "findings"):
            raw_findings = row["findings"] if view != "all" else draft.get("findings")
            for f in raw_findings or []:
                if not isinstance(f, dict):
                    continue
                total_findings += 1
                unit = units.get(f.get("unit_id"), {})
                applicable_scope = str(f.get("applicable_scope") or "").strip()
                confounder_note = str(f.get("confounder_note") or "").strip()
                claim_type = str(f.get("claim_type") or "").strip()
                evidence_quality = (
                    dict(f["evidence_quality"])
                    if isinstance(f.get("evidence_quality"), dict)
                    else {}
                )
                unit_evidence_profile = (
                    dict(unit["evidence_profile"])
                    if isinstance(unit.get("evidence_profile"), dict)
                    else {}
                )
                haystack = " ".join(
                    [
                        row["title"],
                        str(f.get("statement", "")),
                        str(f.get("conditions", "")),
                        str(f.get("assessment_rationale", "")),
                        applicable_scope,
                        confounder_note,
                        str(unit.get("question", "")),
                    ]
                ).lower()
                pages = sorted(
                    {locators[lid]["page"] for lid in f.get("locator_ids", []) if lid in locators}
                )
                finding_haystacks.append(haystack)
                finding_rows.append(
                    {
                        "material_id": row["material_id"],
                        "material_title": row["title"],
                        "material_type": row["material_type"],
                        "domain_code": row["domain_code"],
                        "domain_name": row["domain_name"],
                        "domain_codes": list(row.get("domain_codes") or [row["domain_code"]]),
                        "domain_names": list(row.get("domain_names") or [row["domain_name"]]),
                        "unit_question": unit.get("question", ""),
                        "finding_id": f.get("finding_id", ""),
                        "relation_to_l1": f.get("relation_to_l1", "supports"),
                        "statement": f.get("statement", ""),
                        "conditions": f.get("conditions", ""),
                        "assessment": f.get("assessment", "unassessed"),
                        "assessment_rationale": f.get("assessment_rationale", ""),
                        "evidence_basis": infer_evidence_basis(
                            f, material_type=str(row.get("material_type") or "")
                        ),
                        "claim_type": claim_type,
                        "applicable_scope": applicable_scope,
                        "confounder_note": confounder_note,
                        "evidence_quality": evidence_quality,
                        "unit_evidence_profile": unit_evidence_profile,
                        "measurement_count": len(f.get("measurement_ids", [])),
                        "observation_count": len(f.get("observation_ids") or []),
                        "pages": pages,
                    }
                )
        else:
            total_findings += int(row.get("findings_count") or 0)

        if view in ("all", "observations"):
            raw_observations = (
                row.get("observations") if view != "all" else draft.get("observations")
            )
            for obs in raw_observations or []:
                if not isinstance(obs, dict):
                    continue
                total_observations += 1
                uid = str(obs.get("unit_id") or "").strip()
                unit = units.get(uid, {})
                method = str(obs.get("method") or "").strip()
                obs_obj = str(obs.get("observation_object") or "").strip()
                sample_names = [
                    str(samples.get(sid, {}).get("name") or sid).strip()
                    for sid in (obs.get("sample_ids") or [])
                    if str(sid).strip()
                ]
                summary = str(obs.get("summary") or "").strip()
                cond_text = humanize_conditions(str(obs.get("conditions") or ""))
                ts_id = str(obs.get("test_system_id") or "").strip()
                ts_name = test_systems.get(ts_id, ts_id) if ts_id else ""
                pages = sorted(
                    {locators[lid]["page"] for lid in obs.get("locator_ids", []) if lid in locators}
                )
                haystack = " ".join(
                    [
                        row["title"],
                        str(unit.get("question", "")),
                        method,
                        MEASUREMENT_OBJECT_LABELS.get(obs_obj, ""),
                        *sample_names,
                        summary,
                        cond_text,
                        ts_name,
                    ]
                ).lower()
                observation_haystacks.append(haystack)
                observation_rows.append(
                    {
                        "material_id": row["material_id"],
                        "material_title": row["title"],
                        "material_type": row["material_type"],
                        "domain_code": row["domain_code"],
                        "domain_name": row["domain_name"],
                        "domain_codes": list(row.get("domain_codes") or [row["domain_code"]]),
                        "domain_names": list(row.get("domain_names") or [row["domain_name"]]),
                        "unit_id": uid,
                        "unit_question": unit.get("question", ""),
                        "observation_id": str(obs.get("observation_id") or "").strip(),
                        "method": method,
                        "observation_object": obs_obj,
                        "sample_names": sample_names,
                        "summary": summary,
                        "conditions": cond_text,
                        "test_system_name": ts_name,
                        "pages": pages,
                    }
                )
        else:
            total_observations += int(row.get("observations_count") or 0)

    return {
        "measurements": measurement_rows,
        "m_haystacks": measurement_haystacks,
        "findings": finding_rows,
        "f_haystacks": finding_haystacks,
        "observations": observation_rows,
        "o_haystacks": observation_haystacks,
        "top_metrics": metric_counts.most_common(12) if view in ("all", "measurements") else [],
        "top_routes": route_counts.most_common(12) if view in ("all", "measurements") else [],
        "total_measurements": total_measurements,
        "total_findings": total_findings,
        "total_observations": total_observations,
    }


def project_library_views(
    conn,
    *,
    domain_code: str = "",
    material_type: str = "",
    metric: str = "",
    process_route: str = "",
    assessment: str = "",
    evidence_basis: str = "",
    data_origin: str = "",
    measurement_object: str = "",
    claim_type: str = "",
    observation_object: str = "",
    query: str = "",
    view: str = "all",
    page: int | None = None,
    per_page: int | None = None,
) -> dict:
    """Project confirmed materials into Science Library views, optionally scoped to one view & page."""
    if view not in ("all", "measurements", "findings", "observations"):
        view = "all"

    conn_info = getattr(conn, "info", None)
    conn_key = (
        getattr(conn_info, "host", ""),
        getattr(conn_info, "port", 0),
        getattr(conn_info, "dbname", ""),
    )
    watermark = _library_cache_watermark(conn)
    cache_key = (conn_key, watermark, view, domain_code, material_type)

    with _LIBRARY_PROJ_LOCK:
        base = _LIBRARY_PROJ_CACHE.get(cache_key)
        if base is not None:
            _LIBRARY_PROJ_CACHE.move_to_end(cache_key)

    if base is None:
        base = _build_library_base_projection(
            conn, domain_code=domain_code, material_type=material_type, view=view
        )
        with _LIBRARY_PROJ_LOCK:
            _LIBRARY_PROJ_CACHE[cache_key] = base
            _LIBRARY_PROJ_CACHE.move_to_end(cache_key)
            while len(_LIBRARY_PROJ_CACHE) > _LIBRARY_PROJ_CACHE_MAX:
                _LIBRARY_PROJ_CACHE.popitem(last=False)

    q = query.strip().lower()
    route_filter = process_route.strip()
    target_metric = humanize_metric(metric) if metric else ""
    do_filter = data_origin.strip()
    mo_filter = measurement_object.strip()

    if not target_metric and not route_filter and not do_filter and not mo_filter and not q:
        measurement_rows = base["measurements"]
    else:
        measurement_rows = [
            row
            for row, hay in zip(base["measurements"], base["m_haystacks"], strict=True)
            if (not target_metric or row["metric"] == target_metric)
            and (not route_filter or row["sample_process_route"] == route_filter)
            and (not do_filter or row["data_origin"] == do_filter)
            and (not mo_filter or row["measurement_object"] == mo_filter)
            and (not q or q in hay)
        ]

    eb_filter = evidence_basis.strip()
    ct_filter = claim_type.strip()
    if not assessment and not eb_filter and not ct_filter and not q:
        finding_rows = base["findings"]
    else:
        finding_rows = [
            row
            for row, hay in zip(base["findings"], base["f_haystacks"], strict=True)
            if (not assessment or row["assessment"] == assessment)
            and (not eb_filter or row["evidence_basis"] == eb_filter)
            and (not ct_filter or row["claim_type"] == ct_filter)
            and (not q or q in hay)
        ]

    oo_filter = observation_object.strip()
    if not oo_filter and not q:
        observation_rows = base["observations"]
    else:
        observation_rows = [
            row
            for row, hay in zip(base["observations"], base["o_haystacks"], strict=True)
            if (not oo_filter or row["observation_object"] == oo_filter) and (not q or q in hay)
        ]

    filtered_measurements = len(measurement_rows)
    filtered_findings = len(finding_rows)
    filtered_observations = len(observation_rows)
    safe_page = 1
    safe_per_page = per_page or 0
    total_pages = 1
    if page is not None and per_page is not None and per_page > 0:
        safe_per_page = max(1, int(per_page))
        if view == "findings":
            active_total = filtered_findings
        elif view == "observations":
            active_total = filtered_observations
        else:
            active_total = filtered_measurements
        total_pages = max(1, (active_total + safe_per_page - 1) // safe_per_page)
        safe_page = min(max(1, int(page)), total_pages)
        start = (safe_page - 1) * safe_per_page
        end = start + safe_per_page
        if view == "findings":
            finding_rows = finding_rows[start:end]
        elif view == "observations":
            observation_rows = observation_rows[start:end]
        elif view == "measurements":
            measurement_rows = measurement_rows[start:end]
        else:
            measurement_rows = measurement_rows[start:end]
            finding_rows = finding_rows[start:end]
            observation_rows = observation_rows[start:end]

    return {
        "measurements": list(measurement_rows),
        "findings": list(finding_rows),
        "observations": list(observation_rows),
        "top_metrics": base["top_metrics"],
        "top_routes": base["top_routes"],
        "total_measurements": base["total_measurements"],
        "total_findings": base["total_findings"],
        "total_observations": base["total_observations"],
        "filtered_measurements": filtered_measurements,
        "filtered_findings": filtered_findings,
        "filtered_observations": filtered_observations,
        "page": safe_page,
        "per_page": safe_per_page,
        "total_pages": total_pages,
    }


def _placeholder_title(goal_input: str) -> str:
    first_line = next(
        (line.strip() for line in goal_input.splitlines() if line.strip()), "研发任务"
    )
    return first_line[:32] + ("…" if len(first_line) > 32 else "")


def _normalize_reference_domains(
    conn,
    primary_domain_code: str,
    reference_domains: list[str] | tuple[str, ...] | None,
) -> list[str]:
    if not reference_domains:
        return []
    primary = primary_domain_code.strip()
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in reference_domains:
        code = str(raw or "").strip()
        if not code or code == primary or code in seen:
            continue
        get_domain(conn, code)
        seen.add(code)
        cleaned.append(code)
    return cleaned


def _hydrate_rd_task_reference_domains(conn, rows: list[dict]) -> None:
    if not rows:
        return
    all_codes: set[str] = set()
    for row in rows:
        raw_refs = row.get("reference_domains")
        if isinstance(raw_refs, list):
            codes = [str(c).strip() for c in raw_refs if str(c).strip()]
        else:
            codes = []
        row["reference_domains"] = codes
        all_codes.update(codes)
    name_map: dict[str, str] = {}
    if all_codes:
        dom_rows = conn.execute(
            "SELECT domain_code, name FROM domains WHERE domain_code = ANY(%s)",
            (list(all_codes),),
        ).fetchall()
        name_map = {d["domain_code"]: d["name"] for d in dom_rows}
    for row in rows:
        row["reference_domain_names"] = [
            name_map.get(code, code) for code in row["reference_domains"]
        ]


def create_rd_task(
    conn,
    *,
    domain_code: str,
    goal_input: str,
    created_by: str,
    reference_domains: list[str] | tuple[str, ...] | None = None,
) -> dict:
    """Create a new R&D task with unique MB-RD-XXXX ID and optional cross-domain references."""
    primary = domain_code.strip()
    get_domain(conn, primary)
    ref_codes = _normalize_reference_domains(conn, primary, reference_domains)
    seq = conn.execute("SELECT nextval('rd_task_seq') AS n").fetchone()["n"]
    tid = f"MB-RD-{seq:04d}"
    placeholder = _placeholder_title(goal_input)
    conn.execute(
        """
        INSERT INTO rd_tasks (
            task_id, domain_code, reference_domains, title, title_customized,
            goal_input, plan_status, created_by
        )
        VALUES (%s, %s, %s, %s, false, %s, 'running', %s)
        """,
        (tid, primary, Jsonb(ref_codes), placeholder, goal_input.strip(), created_by),
    )
    return get_rd_task(conn, tid)


def update_rd_task_title(conn, task_id: str, new_title: str) -> dict:
    cleaned = new_title.strip()
    if not cleaned:
        raise ValueError("任务标题不能为空")
    task = get_rd_task(conn, task_id)
    plan_draft = task.get("plan_draft")
    if isinstance(plan_draft, dict):
        plan_draft = {**plan_draft, "generated_title": cleaned}
        conn.execute(
            """
            UPDATE rd_tasks
               SET title = %s, title_customized = true, plan_draft = %s,
                   revision = revision + 1, updated_at = clock_timestamp()
             WHERE task_id = %s
            """,
            (cleaned, Jsonb(plan_draft), task_id),
        )
    else:
        conn.execute(
            """
            UPDATE rd_tasks
               SET title = %s, title_customized = true,
                   revision = revision + 1, updated_at = clock_timestamp()
             WHERE task_id = %s
            """,
            (cleaned, task_id),
        )
    return get_rd_task(conn, task_id)


def get_rd_task(conn, task_id: str) -> dict:
    row = conn.execute(
        """
        SELECT t.*, d.name AS domain_name, m.title AS produced_material_title, m.status AS produced_material_status
          FROM rd_tasks t
          JOIN domains d ON d.domain_code = t.domain_code
          LEFT JOIN materials m ON m.material_id = t.produced_material_id
         WHERE t.task_id = %s
        """,
        (task_id,),
    ).fetchone()
    if not row:
        raise LookupError(f"未找到研发任务: {task_id}")
    _hydrate_rd_task_reference_domains(conn, [row])
    return row


def list_rd_tasks(conn, *, domain_code: str = "") -> list[dict]:
    if domain_code:
        rows = conn.execute(
            """
            SELECT t.*, d.name AS domain_name, m.title AS produced_material_title, m.status AS produced_material_status
              FROM rd_tasks t
              JOIN domains d ON d.domain_code = t.domain_code
              LEFT JOIN materials m ON m.material_id = t.produced_material_id
             WHERE t.domain_code = %s
             ORDER BY t.updated_at DESC, t.created_at DESC
            """,
            (domain_code,),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT t.*, d.name AS domain_name, m.title AS produced_material_title, m.status AS produced_material_status
              FROM rd_tasks t
              JOIN domains d ON d.domain_code = t.domain_code
              LEFT JOIN materials m ON m.material_id = t.produced_material_id
             ORDER BY t.updated_at DESC, t.created_at DESC
            """
        ).fetchall()
    _hydrate_rd_task_reference_domains(conn, rows)
    return rows


def recover_stale_runs(
    conn,
    *,
    stale_seconds: int | None = None,
    exclude_run_ids: tuple[str, ...] | list[str] | set[str] = (),
) -> int:
    """Recover orphaned or heartbeat-timed-out running agent_runs so users can retry cleanly."""
    msg = "后台任务中断或超时，已自动回收，请点击重试"
    excluded = [str(r) for r in exclude_run_ids if str(r).strip()]
    if stale_seconds is None:
        if excluded:
            rows = conn.execute(
                """
                UPDATE agent_runs
                   SET state = 'failed',
                       stage_detail = '任务中断已自动回收',
                       error_code = 'WORKER_RECOVERED',
                       error_message = %s,
                       completed_at = clock_timestamp()
                 WHERE state = 'running'
                   AND NOT (run_id = ANY(%s))
                RETURNING run_id, target_kind, target_id, expected_revision
                """,
                (msg, excluded),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                UPDATE agent_runs
                   SET state = 'failed',
                       stage_detail = '任务中断已自动回收',
                       error_code = 'WORKER_RECOVERED',
                       error_message = %s,
                       completed_at = clock_timestamp()
                 WHERE state = 'running'
                RETURNING run_id, target_kind, target_id, expected_revision
                """,
                (msg,),
            ).fetchall()
    else:
        if excluded:
            rows = conn.execute(
                """
                UPDATE agent_runs
                   SET state = 'failed',
                       stage_detail = '任务超时已自动回收',
                       error_code = 'WORKER_RECOVERED',
                       error_message = %s,
                       completed_at = clock_timestamp()
                 WHERE state = 'running'
                   AND COALESCE(heartbeat_at, started_at) < clock_timestamp() - make_interval(secs => %s)
                   AND NOT (run_id = ANY(%s))
                RETURNING run_id, target_kind, target_id, expected_revision
                """,
                (msg, int(stale_seconds), excluded),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                UPDATE agent_runs
                   SET state = 'failed',
                       stage_detail = '任务超时已自动回收',
                       error_code = 'WORKER_RECOVERED',
                       error_message = %s,
                       completed_at = clock_timestamp()
                 WHERE state = 'running'
                   AND COALESCE(heartbeat_at, started_at) < clock_timestamp() - make_interval(secs => %s)
                RETURNING run_id, target_kind, target_id, expected_revision
                """,
                (msg, int(stale_seconds)),
            ).fetchall()

    for row in rows:
        kind = row["target_kind"]
        tid = row["target_id"]
        rev = row["expected_revision"]
        if kind == "material_extract":
            conn.execute(
                """
                UPDATE materials
                   SET status = 'failed', error_message = %s, updated_at = clock_timestamp()
                 WHERE material_id = %s AND revision = %s AND status = 'running'
                """,
                (msg, tid, rev),
            )
        elif kind == "rd_plan":
            conn.execute(
                """
                UPDATE rd_tasks
                   SET plan_status = 'failed', error_message = %s, updated_at = clock_timestamp()
                 WHERE task_id = %s AND revision = %s AND plan_status = 'running'
                """,
                (msg, tid, rev),
            )
        elif kind == "rd_feedback":
            conn.execute(
                """
                UPDATE rd_tasks
                   SET error_message = %s, updated_at = clock_timestamp()
                 WHERE task_id = %s AND revision = %s AND plan_status = 'locked'
                """,
                (msg, tid, rev),
            )
    return len(rows)


_TARGET_KIND_LABELS = {
    "material_extract": "素材解析与核对",
    "rd_plan": "研发方案设计",
    "rd_feedback": "实验回流评估",
}


def summarize_cost_totals(conn) -> dict:
    """Return lightweight aggregate cost, call count, and run count from agent_runs.provenance."""
    rows = conn.execute(
        """
        SELECT provenance
          FROM agent_runs
         WHERE provenance IS NOT NULL
           AND jsonb_typeof(provenance) = 'array'
        """
    ).fetchall()
    total_cost_usd = 0.0
    total_calls = 0
    total_runs = 0
    for row in rows:
        prov = row.get("provenance")
        if not isinstance(prov, list):
            continue
        total_runs += 1
        for st in prov:
            if not isinstance(st, dict):
                continue
            total_calls += 1
            cost = st.get("total_cost_usd")
            if isinstance(cost, (int, float)) and not isinstance(cost, bool):
                total_cost_usd += float(cost)
    return {
        "total_cost_usd": round(total_cost_usd, 6),
        "total_calls": total_calls,
        "total_runs": total_runs,
    }


def list_cost_ledger(
    conn,
    *,
    target_kind: str = "",
    state: str = "",
    days: int = 0,
    query: str = "",
    page: int | None = None,
    per_page: int | None = None,
) -> dict:
    """Query per-run LLM cost ledger joined with materials/rd_tasks and domains."""
    clauses = ["1=1"]
    params: list[object] = []
    if target_kind.strip():
        clauses.append("r.target_kind = %s")
        params.append(target_kind.strip())
    if state.strip():
        clauses.append("r.state = %s")
        params.append(state.strip())
    if days > 0:
        clauses.append(
            "COALESCE(r.completed_at, r.started_at) >= clock_timestamp() - make_interval(days => %s)"
        )
        params.append(int(days))

    rows = conn.execute(
        f"""
        SELECT r.run_id, r.target_kind, r.target_id, r.state, r.created_by,
               r.started_at, r.completed_at, r.provenance,
               COALESCE(m.title, t.title, '') AS target_title,
               COALESCE(m.file_name, '') AS file_name,
               COALESCE(d.name, '') AS domain_name
          FROM agent_runs r
          LEFT JOIN materials m
            ON r.target_kind = 'material_extract' AND m.material_id = r.target_id
          LEFT JOIN rd_tasks t
            ON r.target_kind IN ('rd_plan', 'rd_feedback') AND t.task_id = r.target_id
          LEFT JOIN domains d
            ON d.domain_code = COALESCE(m.domain_code, t.domain_code)
         WHERE {" AND ".join(clauses)}
         ORDER BY COALESCE(r.completed_at, r.started_at) DESC, r.run_id DESC
        """,
        params,
    ).fetchall()

    q = query.strip().lower()
    items: list[dict] = []
    total_cost_usd = 0.0
    total_calls = 0
    succeeded_runs = 0
    sum_in_tokens = 0
    sum_out_tokens = 0
    sum_cache_read = 0
    sum_cache_create = 0
    sum_duration_ms = 0
    kind_agg: dict[str, dict] = {}

    for row in rows:
        prov = row.get("provenance")
        prov_list = prov if isinstance(prov, list) else []
        models: list[str] = []
        endpoints: list[str] = []
        stages: list[dict] = []
        run_duration_ms = 0
        run_in_tokens = 0
        run_out_tokens = 0
        run_cache_read = 0
        run_cache_create = 0
        run_cost_usd = 0.0
        call_count = 0

        for st in prov_list:
            if not isinstance(st, dict):
                continue
            call_count += 1
            model_name = str(st.get("model") or "").strip()
            ep_name = str(st.get("endpoint_name") or "").strip()
            if model_name and model_name not in models:
                models.append(model_name)
            if ep_name and ep_name not in endpoints:
                endpoints.append(ep_name)
            dur_raw = st.get("duration_ms")
            dur_ms = (
                int(dur_raw)
                if isinstance(dur_raw, (int, float)) and not isinstance(dur_raw, bool)
                else 0
            )
            cost_raw = st.get("total_cost_usd")
            cost_val = (
                float(cost_raw)
                if isinstance(cost_raw, (int, float)) and not isinstance(cost_raw, bool)
                else 0.0
            )
            usage = st.get("usage") if isinstance(st.get("usage"), dict) else {}
            st_in = int(usage.get("input_tokens") or 0)
            st_out = int(usage.get("output_tokens") or 0)
            st_cr = int(usage.get("cache_read_input_tokens") or 0)
            st_cc = int(usage.get("cache_creation_input_tokens") or 0)

            run_duration_ms += dur_ms
            run_cost_usd += cost_val
            run_in_tokens += st_in
            run_out_tokens += st_out
            run_cache_read += st_cr
            run_cache_create += st_cc
            stages.append(
                {
                    "stage": str(st.get("stage") or ""),
                    "model": model_name,
                    "endpoint_name": ep_name,
                    "duration_ms": dur_ms,
                    "cost_usd": round(cost_val, 6),
                }
            )

        if q:
            haystack = " ".join(
                [
                    str(row["run_id"]),
                    str(row["target_id"]),
                    str(row["target_title"]),
                    str(row["file_name"]),
                    str(row["domain_name"]),
                    str(row["created_by"]),
                    *models,
                    *endpoints,
                ]
            ).lower()
            if q not in haystack:
                continue

        kind = row["target_kind"]
        kind_label = _TARGET_KIND_LABELS.get(kind, kind)
        target_id = row["target_id"]
        target_url = (
            f"/sources/{target_id}" if kind == "material_extract" else f"/tasks/{target_id}"
        )

        item = {
            "run_id": row["run_id"],
            "target_kind": kind,
            "target_kind_label": kind_label,
            "target_id": target_id,
            "target_url": target_url,
            "target_title": row["target_title"],
            "file_name": row["file_name"],
            "domain_name": row["domain_name"],
            "state": row["state"],
            "created_by": row["created_by"],
            "started_at": row["started_at"],
            "completed_at": row["completed_at"],
            "call_count": call_count,
            "models": models,
            "endpoints": endpoints,
            "duration_ms": run_duration_ms,
            "input_tokens": run_in_tokens,
            "output_tokens": run_out_tokens,
            "cache_read_tokens": run_cache_read,
            "cache_creation_tokens": run_cache_create,
            "cost_usd": round(run_cost_usd, 6),
            "stages": stages,
        }
        items.append(item)

        total_cost_usd += run_cost_usd
        total_calls += call_count
        if row["state"] == "succeeded":
            succeeded_runs += 1
        sum_in_tokens += run_in_tokens
        sum_out_tokens += run_out_tokens
        sum_cache_read += run_cache_read
        sum_cache_create += run_cache_create
        sum_duration_ms += run_duration_ms

        bucket = kind_agg.setdefault(
            kind,
            {
                "target_kind": kind,
                "label": kind_label,
                "runs": 0,
                "calls": 0,
                "cost_usd": 0.0,
            },
        )
        bucket["runs"] += 1
        bucket["calls"] += call_count
        bucket["cost_usd"] = round(bucket["cost_usd"] + run_cost_usd, 6)

    total_runs = len(items)
    ordered_kinds = [k for k in _TARGET_KIND_LABELS if k in kind_agg] + [
        k for k in kind_agg if k not in _TARGET_KIND_LABELS
    ]
    by_kind = [kind_agg[k] for k in ordered_kinds]

    safe_page = 1
    safe_per_page = per_page or 0
    total_pages = 1
    if page is not None and per_page is not None and per_page > 0:
        safe_per_page = max(1, int(per_page))
        total_pages = max(1, (total_runs + safe_per_page - 1) // safe_per_page)
        safe_page = min(max(1, int(page)), total_pages)
        start = (safe_page - 1) * safe_per_page
        items = items[start : start + safe_per_page]

    return {
        "summary": {
            "total_cost_usd": round(total_cost_usd, 6),
            "total_calls": total_calls,
            "total_runs": total_runs,
            "succeeded_runs": succeeded_runs,
            "avg_cost_per_run": round(total_cost_usd / total_runs, 6) if total_runs else 0.0,
            "input_tokens": sum_in_tokens,
            "output_tokens": sum_out_tokens,
            "cache_read_tokens": sum_cache_read,
            "cache_creation_tokens": sum_cache_create,
            "total_duration_ms": sum_duration_ms,
            "by_kind": by_kind,
        },
        "items": items,
        "total_items": total_runs,
        "page": safe_page,
        "per_page": safe_per_page,
        "total_pages": total_pages,
    }


HITL_TARGET_KINDS = ("material", "rd_task")
HITL_ACTION_TYPES = ("inline_edit", "confirm_with_edit", "nl_revise")


def record_hitl_revision(
    conn,
    *,
    target_kind: str,
    target_id: str,
    domain_code: str,
    action_type: str,
    instruction: str = "",
    diff_summary: dict | None = None,
    actor: str = "researcher",
) -> str:
    """Persist a single HITL revision event for offline RSI attribution."""
    tk = str(target_kind or "").strip()
    if tk not in HITL_TARGET_KINDS:
        raise ValueError(f"不支持的 HITL target_kind: {tk}")
    at = str(action_type or "").strip()
    if at not in HITL_ACTION_TYPES:
        raise ValueError(f"不支持的 HITL action_type: {at}")
    tid = str(target_id or "").strip()
    if not tid:
        raise ValueError("target_id 不能为空")
    event_id = f"hitl_{uuid4().hex[:16]}"
    conn.execute(
        """
        INSERT INTO hitl_revisions (
            revision_event_id, target_kind, target_id, domain_code,
            action_type, instruction, diff_summary, actor
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            event_id,
            tk,
            tid,
            str(domain_code or "").strip(),
            at,
            str(instruction or "").strip(),
            Jsonb(diff_summary if isinstance(diff_summary, dict) else {}),
            str(actor or "researcher").strip() or "researcher",
        ),
    )
    return event_id


def list_hitl_revisions(
    conn,
    *,
    domain_code: str = "",
    target_kind: str = "",
    since_ts=None,
    limit: int = 200,
) -> list[dict]:
    """List HITL revision events filtered by domain, target kind, and optional watermark."""
    clauses: list[str] = []
    params: list[object] = []
    if domain_code:
        clauses.append("domain_code = %s")
        params.append(domain_code.strip())
    if target_kind:
        clauses.append("target_kind = %s")
        params.append(target_kind.strip())
    if since_ts:
        clauses.append("created_at > %s")
        params.append(since_ts)
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    safe_limit = max(1, min(1000, int(limit or 200)))
    params.append(safe_limit)
    rows = conn.execute(
        f"""
        SELECT revision_event_id, target_kind, target_id, domain_code,
               action_type, instruction, diff_summary, actor, created_at
          FROM hitl_revisions
         {where_sql}
         ORDER BY created_at DESC, revision_event_id DESC
         LIMIT %s
        """,
        tuple(params),
    ).fetchall()
    return [dict(r) for r in rows]
