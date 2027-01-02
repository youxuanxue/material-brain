"""Step 2 behavior tests: domain_rules migration, extract_mode settings, and /settings HTTP routes."""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from material_brain import db, web


@pytest.fixture()
def pg_dsn(monkeypatch):
    initdb = shutil.which("initdb")
    pg_ctl = shutil.which("pg_ctl")
    if not initdb or not pg_ctl:
        pytest.skip("PostgreSQL binaries (initdb/pg_ctl) not available")

    with tempfile.TemporaryDirectory() as tmp_root:
        tmp_path = Path(tmp_root)
        data_dir = tmp_path / "pgdata"
        sock_dir = tmp_path / "sock"
        sock_dir.mkdir(parents=True, exist_ok=True)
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
                db.upsert_account(conn, "researcher", "pw-test")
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


def _login_client(app) -> object:
    client = app.test_client()
    login_html = client.get("/login").get_data(as_text=True)
    resp = client.post(
        "/login",
        data={
            "_csrf": _csrf(login_html),
            "username": "researcher",
            "password": "pw-test",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303
    return client


def test_init_schema_idempotent_migration_and_default_domain_rules(pg_dsn):
    with db.connect() as conn:
        # Simulate an older schema without domain_rules / extract_mode, then re-run init_schema twice
        conn.execute("ALTER TABLE domains DROP COLUMN IF EXISTS domain_rules")
        conn.execute("ALTER TABLE model_settings DROP COLUMN IF EXISTS extract_mode")
        conn.commit()

        db.init_schema(conn)
        db.init_schema(conn)
        conn.commit()

        sep = db.get_domain(conn, "separator-coating")
        assert "test_systems[]" in sep["domain_rules"]
        assert "ingredients[]" in sep["domain_rules"]
        assert "substrate" in sep["domain_rules"]
        assert "coating_layer" in sep["domain_rules"]
        assert "composite_separator" in sep["domain_rules"]
        assert "MD" in sep["domain_rules"]
        assert "TD" in sep["domain_rules"]
        assert "area_based" in sep["domain_rules"]

        ela = db.get_domain(conn, "elastomer-compound")
        assert "process_params[]" in ela["domain_rules"]
        assert "measurements[]" in ela["domain_rules"]
        assert "ZnO" in ela["domain_rules"]
        assert "硬脂酸" in ela["domain_rules"]
        assert "ingredients[]" in ela["domain_rules"]
        assert "phr" in ela["domain_rules"]

        # Non-empty custom domain_rules on built-in domain is preserved on re-init
        conn.execute(
            "UPDATE domains SET domain_rules = %s WHERE domain_code = %s",
            ("custom-preserved-rule", "separator-coating"),
        )
        conn.commit()
        db.init_schema(conn)
        conn.commit()
        assert db.get_domain(conn, "separator-coating")["domain_rules"] == "custom-preserved-rule"


def test_domain_crud_persists_domain_rules(pg_dsn):
    with db.connect() as conn:
        created = db.create_domain(
            conn,
            "solid-electrolyte",
            "固态电解质",
            description="硫化物与氧化物固态电解质",
            standard_metrics="离子电导率 (S cm^-1)、活化能 (eV)",
            domain_rules="  必须标注测试温度与压实密度  ",
        )
        assert created["domain_rules"] == "必须标注测试温度与压实密度"

        updated = db.update_domain(
            conn,
            "solid-electrolyte",
            "固态电解质",
            description="硫化物与氧化物固态电解质",
            standard_metrics="离子电导率 (S cm^-1)、活化能 (eV)",
            domain_rules="  严禁混淆体相与晶界电导率  ",
        )
        conn.commit()
        assert updated["domain_rules"] == "严禁混淆体相与晶界电导率"
        assert (
            db.get_domain(conn, "solid-electrolyte")["domain_rules"] == "严禁混淆体相与晶界电导率"
        )


def test_model_settings_extract_mode_validation_and_persistence(pg_dsn):
    with db.connect() as conn:
        cfg0 = db.load_model_settings(conn, include_secret=False)
        assert cfg0["extract_mode"] == "staged"

        cfg1 = db.save_model_settings(
            conn,
            provider_base_url=cfg0["provider_base_url"],
            api_key="",
            model=cfg0["model"],
            proxy_url=cfg0["proxy_url"],
            timeout_seconds=cfg0["timeout_seconds"],
            max_budget_usd=cfg0["max_budget_usd"],
            worker_concurrency=cfg0["worker_concurrency"],
            max_attempts=cfg0["max_attempts"],
            auto_refine_rounds=cfg0["auto_refine_rounds"],
            extract_mode="single",
            expected_version=cfg0["version"],
            actor="researcher",
        )
        assert cfg1["extract_mode"] == "single"

        # extract_mode=None preserves existing value ("single")
        cfg2 = db.save_model_settings(
            conn,
            provider_base_url=cfg1["provider_base_url"],
            api_key="",
            model=cfg1["model"],
            proxy_url=cfg1["proxy_url"],
            timeout_seconds=cfg1["timeout_seconds"],
            max_budget_usd=cfg1["max_budget_usd"],
            worker_concurrency=cfg1["worker_concurrency"],
            max_attempts=cfg1["max_attempts"],
            auto_refine_rounds=cfg1["auto_refine_rounds"],
            extract_mode=None,
            expected_version=cfg1["version"],
            actor="researcher",
        )
        assert cfg2["extract_mode"] == "single"

        cfg3 = db.save_runtime_globals(
            conn,
            timeout_seconds=cfg2["timeout_seconds"],
            max_budget_usd=cfg2["max_budget_usd"],
            worker_concurrency=cfg2["worker_concurrency"],
            max_attempts=cfg2["max_attempts"],
            auto_refine_rounds=cfg2["auto_refine_rounds"],
            extract_mode="staged",
            expected_version=cfg2["version"],
            actor="researcher",
        )
        assert cfg3["extract_mode"] == "staged"

        with pytest.raises(ValueError, match="抽取模式"):
            db.save_model_settings(
                conn,
                provider_base_url=cfg3["provider_base_url"],
                api_key="",
                model=cfg3["model"],
                timeout_seconds=cfg3["timeout_seconds"],
                max_budget_usd=cfg3["max_budget_usd"],
                extract_mode="invalid_mode",
                expected_version=cfg3["version"],
                actor="researcher",
            )

        with pytest.raises(ValueError, match="抽取模式"):
            db.save_runtime_globals(
                conn,
                timeout_seconds=cfg3["timeout_seconds"],
                max_budget_usd=cfg3["max_budget_usd"],
                extract_mode="invalid_mode",
                expected_version=cfg3["version"],
                actor="researcher",
            )


def test_settings_http_routes_persist_domain_rules_and_extract_mode(pg_dsn):
    assert web.VAR_LABELS["{domain_rules}"] == "领域专属约束"

    app = web.create_app()
    client = _login_client(app)

    settings_resp = client.get("/settings?tab=runtime")
    assert settings_resp.status_code == 200
    csrf = _csrf(settings_resp.get_data(as_text=True))

    with db.connect() as conn:
        cfg = db.load_model_settings(conn, include_secret=False)

    # POST /settings/runtime saves extract_mode=single
    rt_resp = client.post(
        "/settings/runtime",
        data={
            "_csrf": csrf,
            "timeout_seconds": str(cfg["timeout_seconds"]),
            "max_budget_usd": str(cfg["max_budget_usd"]),
            "worker_concurrency": str(cfg["worker_concurrency"]),
            "max_attempts": str(cfg["max_attempts"]),
            "auto_refine_rounds": str(cfg["auto_refine_rounds"]),
            "extract_mode": "single",
            "version": str(cfg["version"]),
        },
        follow_redirects=False,
    )
    assert rt_resp.status_code == 303
    with db.connect() as conn:
        cfg_after_rt = db.load_model_settings(conn, include_secret=False)
        assert cfg_after_rt["extract_mode"] == "single"

    # POST /settings saves extract_mode=staged
    post_resp = client.post(
        "/settings",
        data={
            "_csrf": csrf,
            "provider_base_url": cfg_after_rt["provider_base_url"],
            "api_key": "",
            "model": cfg_after_rt["model"],
            "proxy_url": cfg_after_rt["proxy_url"],
            "timeout_seconds": str(cfg_after_rt["timeout_seconds"]),
            "max_budget_usd": str(cfg_after_rt["max_budget_usd"]),
            "worker_concurrency": str(cfg_after_rt["worker_concurrency"]),
            "max_attempts": str(cfg_after_rt["max_attempts"]),
            "auto_refine_rounds": str(cfg_after_rt["auto_refine_rounds"]),
            "extract_mode": "staged",
            "version": str(cfg_after_rt["version"]),
        },
        follow_redirects=False,
    )
    assert post_resp.status_code == 303
    with db.connect() as conn:
        assert db.load_model_settings(conn, include_secret=False)["extract_mode"] == "staged"

    # POST /settings/domains create + update persists domain_rules
    create_resp = client.post(
        "/settings/domains",
        data={
            "_csrf": csrf,
            "mode": "create",
            "domain_code": "thermal-pad",
            "name": "导热垫片",
            "domain_group": "热管理材料",
            "authority_ref": "ASTM D5470",
            "description": "硅胶基导热界面材料",
            "focus_hints": "导热系数与压缩回弹",
            "standard_metrics": "导热系数 (W m^-1 K^-1)",
            "formulation_slots": "硅油基体与氧化铝填料",
            "domain_rules": "1. 填料粒径分布必须写入 specs",
        },
        follow_redirects=False,
    )
    assert create_resp.status_code == 303
    with db.connect() as conn:
        assert db.get_domain(conn, "thermal-pad")["domain_rules"] == "1. 填料粒径分布必须写入 specs"

    update_resp = client.post(
        "/settings/domains",
        data={
            "_csrf": csrf,
            "mode": "update",
            "domain_code": "thermal-pad",
            "name": "导热垫片",
            "domain_group": "热管理材料",
            "authority_ref": "ASTM D5470",
            "description": "硅胶基导热界面材料",
            "focus_hints": "导热系数与压缩回弹",
            "standard_metrics": "导热系数 (W m^-1 K^-1)",
            "formulation_slots": "硅油基体与氧化铝填料",
            "domain_rules": "1. 填料粒径分布必须写入 specs\n2. 热阻需标明测试压力",
        },
        follow_redirects=False,
    )
    assert update_resp.status_code == 303
    with db.connect() as conn:
        assert (
            db.get_domain(conn, "thermal-pad")["domain_rules"]
            == "1. 填料粒径分布必须写入 specs\n2. 热阻需标明测试压力"
        )

    # POST /settings/runtime omitting extract_mode must preserve persisted 'single'
    with db.connect() as conn:
        cfg_cur = db.load_model_settings(conn, include_secret=False)
        db.save_runtime_globals(
            conn,
            timeout_seconds=cfg_cur["timeout_seconds"],
            max_budget_usd=cfg_cur["max_budget_usd"],
            worker_concurrency=cfg_cur["worker_concurrency"],
            max_attempts=cfg_cur["max_attempts"],
            auto_refine_rounds=cfg_cur["auto_refine_rounds"],
            extract_mode="single",
            expected_version=cfg_cur["version"],
            actor="researcher",
        )
        conn.commit()
        cfg_single = db.load_model_settings(conn, include_secret=False)
        assert cfg_single["extract_mode"] == "single"

    omit_resp = client.post(
        "/settings/runtime",
        data={
            "_csrf": csrf,
            "timeout_seconds": str(cfg_single["timeout_seconds"]),
            "max_budget_usd": str(cfg_single["max_budget_usd"]),
            "worker_concurrency": str(cfg_single["worker_concurrency"]),
            "max_attempts": str(cfg_single["max_attempts"]),
            "auto_refine_rounds": str(cfg_single["auto_refine_rounds"]),
            "version": str(cfg_single["version"]),
        },
        follow_redirects=False,
    )
    assert omit_resp.status_code == 303
    with db.connect() as conn:
        assert db.load_model_settings(conn, include_secret=False)["extract_mode"] == "single"


def test_seed_defaults_syncs_default_effort_for_uncustomized_profiles_only(pg_dsn):
    with db.connect() as conn:
        # Simulate legacy DB row with effort='' and is_customized=false
        conn.execute(
            "UPDATE agent_profiles SET effort = '', is_customized = false WHERE agent_key = 'material_chart_extract'"
        )
        # Simulate user-customized row with effort='high' and is_customized=true
        conn.execute(
            "UPDATE agent_profiles SET effort = 'high', is_customized = true WHERE agent_key = 'material_closure_repair'"
        )
        conn.commit()

        db.init_schema(conn)
        conn.commit()

        profiles = db.load_agent_profiles(conn)
        assert profiles["material_chart_extract"]["effort"] == "low"
        assert profiles["material_closure_repair"]["effort"] == "high"


def test_load_agent_profiles_code_ssot_when_not_customized(pg_dsn):
    from material_brain.agent import DEFAULT_AGENT_PROFILES

    with db.connect() as conn:
        # Simulate stale DB row with is_customized=false (e.g., read-only eval-replay against older DB)
        conn.execute(
            """
            UPDATE agent_profiles
               SET system_prompt = 'stale-system',
                   prompt_template = 'stale-template',
                   allowed_tools = '["Read"]'::jsonb,
                   effort = 'high',
                   is_customized = false
             WHERE agent_key = 'material_chart_extract'
            """
        )
        # Simulate user-customized row with is_customized=true
        conn.execute(
            """
            UPDATE agent_profiles
               SET system_prompt = 'custom-system',
                   prompt_template = 'custom-template',
                   allowed_tools = '["Read","Grep"]'::jsonb,
                   effort = 'medium',
                   is_customized = true
             WHERE agent_key = 'material_insight_synth'
            """
        )
        conn.commit()

        # Without calling init_schema(), load_agent_profiles must read code SSOT for uncustomized rows
        profiles = db.load_agent_profiles(conn)
        chart_meta = DEFAULT_AGENT_PROFILES["material_chart_extract"]
        assert profiles["material_chart_extract"]["is_customized"] is False
        assert (
            profiles["material_chart_extract"]["system_prompt"]
            == chart_meta["default_system_prompt"]
        )
        assert (
            profiles["material_chart_extract"]["prompt_template"]
            == chart_meta["default_prompt_template"]
        )
        assert profiles["material_chart_extract"]["allowed_tools"] == list(
            chart_meta["default_tools"]
        )
        assert profiles["material_chart_extract"]["effort"] == chart_meta["default_effort"]
        assert profiles["material_chart_extract"]["default_effort"] == chart_meta["default_effort"]

        # Customized row must preserve DB values
        assert profiles["material_insight_synth"]["is_customized"] is True
        assert profiles["material_insight_synth"]["system_prompt"] == "custom-system"
        assert profiles["material_insight_synth"]["prompt_template"] == "custom-template"
        assert profiles["material_insight_synth"]["allowed_tools"] == ["Read", "Grep"]
        assert profiles["material_insight_synth"]["effort"] == "medium"
        assert (
            profiles["material_insight_synth"]["default_effort"]
            == DEFAULT_AGENT_PROFILES["material_insight_synth"]["default_effort"]
        )


def test_settings_fold_compares_effort_against_default_effort(pg_dsn):
    from material_brain.agent import DEFAULT_AGENT_PROFILES

    app = web.create_app()
    client = _login_client(app)

    # material_chart_extract has non-empty default_effort='low'; fold must stay closed by default
    resp_default = client.get("/settings?tab=agents&agent=material_chart_extract")
    assert resp_default.status_code == 200
    assert '<details class="settings-fold" open>' not in resp_default.get_data(as_text=True)

    # Overriding effort away from default_effort opens the advanced fold
    meta = DEFAULT_AGENT_PROFILES["material_chart_extract"]
    with db.connect() as conn:
        db.save_agent_profile(
            conn,
            "material_chart_extract",
            system_prompt=meta["default_system_prompt"],
            prompt_template=meta["default_prompt_template"],
            allowed_tools=list(meta["default_tools"]),
            effort="high",
            model_override="",
            timeout_override=None,
            max_budget_override=None,
            actor="researcher",
        )
        conn.commit()

    resp_override = client.get("/settings?tab=agents&agent=material_chart_extract")
    assert resp_override.status_code == 200
    assert '<details class="settings-fold" open>' in resp_override.get_data(as_text=True)

    # Resetting restores default_effort='low' and closes the fold again
    with db.connect() as conn:
        db.reset_agent_profile(conn, "material_chart_extract", actor="researcher")
        conn.commit()

    resp_reset = client.get("/settings?tab=agents&agent=material_chart_extract")
    assert resp_reset.status_code == 200
    assert '<details class="settings-fold" open>' not in resp_reset.get_data(as_text=True)
