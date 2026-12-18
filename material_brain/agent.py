"""Sandboxed Claude CLI runner and dual-loop Agent pipelines for MaterialBrain."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import signal
import subprocess
import tempfile
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from .parser import build_readonly_sandbox, parse_source_bytes
from .schemas import (
    AUDIT_REPORT_SCHEMA,
    RD_FEEDBACK_EVAL_SCHEMA,
    RD_PLAN_SCHEMA,
    THREE_LAYER_SCHEMA,
    validate_audit_report,
    validate_rd_feedback_eval,
    validate_rd_plan,
    validate_three_layer,
)

MAX_OUTPUT_BYTES = 4_000_000
DEFAULT_BASE_URL = "https://api.tokenkey.dev"
DEFAULT_MODEL = "gpt-6.3-astra"
DEFAULT_TIMEOUT_SECONDS = 600
DEFAULT_MAX_BUDGET_USD = 2.0


class AgentExecutionError(RuntimeError):
    """Safe-to-display Agent CLI error without leaking credentials."""

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(f"{code}: {message}")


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
) -> list[str]:
    """Build the restricted read-only sandbox Claude CLI command."""
    return [
        executable,
        "--bare",
        "--safe-mode",
        "--restricted",
        "-p",
        "--model",
        model,
        "--tools",
        "Read,Grep,Glob",
        "--allowedTools",
        "Read,Grep,Glob",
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


def build_child_env(api_key: str, endpoint: str, config_dir: Path) -> dict[str, str]:
    """Strict allowlist environment for the child claude process."""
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
    env = {name: os.environ[name] for name in allowlist if name in os.environ}
    env.update(
        {
            "ANTHROPIC_API_KEY": api_key,
            "ANTHROPIC_BASE_URL": endpoint,
            "CLAUDE_CONFIG_DIR": str(config_dir),
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        }
    )
    return env


def invoke_claude_sandbox(
    prompt: str,
    schema: dict,
    sandbox_setup: Callable[[Path], None],
    settings: dict,
    *,
    stage: str = "agent",
) -> tuple[dict, dict]:
    """Run claude -p inside an isolated 0700 read-only sandbox and return (output, provenance)."""
    executable = shutil.which(os.environ.get("MB_AGENT_EXECUTABLE", "claude"))
    if not executable:
        raise AgentExecutionError("AGENT_CLI_MISSING", "未找到 claude CLI 可执行文件")

    model = str(settings.get("model") or DEFAULT_MODEL).strip()
    if not model or model.startswith("-"):
        raise AgentExecutionError("AGENT_CONFIG", "模型名称无效")

    endpoint = str(settings.get("provider_base_url") or DEFAULT_BASE_URL).strip().rstrip("/")
    api_key = str(settings.get("api_key") or "").strip()
    if not api_key or not _valid_https_url(endpoint):
        raise AgentExecutionError(
            "AGENT_CONFIG", "请先在「系统配置」设置有效的 HTTPS 地址与 API Key"
        )

    timeout = float(settings.get("timeout_seconds") or DEFAULT_TIMEOUT_SECONDS)
    budget = float(settings.get("max_budget_usd") or DEFAULT_MAX_BUDGET_USD)
    command = build_claude_command(executable, model, budget, schema)

    execution_id = str(uuid4())
    started_at = datetime.now(UTC).isoformat()
    started = time.monotonic()

    with tempfile.TemporaryDirectory(prefix="mb-agent-sandbox-") as tmp:
        root = Path(tmp)
        os.chmod(root, 0o700)
        config_dir = root / ".claude-cfg"
        config_dir.mkdir(mode=0o700)
        work_dir = root / "workspace"
        work_dir.mkdir(mode=0o755)
        sandbox_setup(work_dir)
        child_env = build_child_env(api_key, endpoint, config_dir)

        with (
            tempfile.TemporaryFile(dir=root) as input_file,
            tempfile.TemporaryFile(dir=root) as output_file,
            tempfile.TemporaryFile(dir=root) as error_file,
        ):
            input_file.write(prompt.encode("utf-8"))
            input_file.seek(0)
            try:
                proc = subprocess.Popen(
                    command,
                    cwd=work_dir,
                    env=child_env,
                    stdin=input_file,
                    stdout=output_file,
                    stderr=error_file,
                    start_new_session=True,
                )
            except OSError as exc:
                raise AgentExecutionError("AGENT_START", f"无法启动 claude CLI: {exc}") from None

            try:
                while proc.poll() is None:
                    if time.monotonic() - started > timeout:
                        raise AgentExecutionError(
                            "AGENT_TIMEOUT", f"Agent 执行超时（>{timeout:g}s）"
                        )
                    total_bytes = (
                        os.fstat(output_file.fileno()).st_size
                        + os.fstat(error_file.fileno()).st_size
                    )
                    if total_bytes > MAX_OUTPUT_BYTES:
                        raise AgentExecutionError(
                            "AGENT_OUTPUT_LIMIT", "Agent 输出超过 4 MB 安全限额"
                        )
                    time.sleep(0.05)
            finally:
                if proc.poll() is None:
                    _stop_process(proc)

            if proc.returncode != 0:
                error_file.seek(0)
                err_tail = error_file.read(1024).decode("utf-8", errors="replace").strip()
                raise AgentExecutionError(
                    "AGENT_FAILED",
                    f"claude CLI 退出失败（exit {proc.returncode}）{': ' + err_tail if err_tail else ''}",
                )

            output_file.seek(0)
            raw = output_file.read(MAX_OUTPUT_BYTES + 1)
            if len(raw) > MAX_OUTPUT_BYTES:
                raise AgentExecutionError("AGENT_OUTPUT_LIMIT", "Agent 响应超过 4 MB 安全限额")

    try:
        envelope = json.loads(raw.decode("utf-8"))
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
        raise AgentExecutionError(
            "AGENT_INVALID_JSON", f"Agent 未返回合法 JSON 结构化结果: {exc}"
        ) from None

    usage = envelope.get("usage") if isinstance(envelope.get("usage"), dict) else {}
    provenance = {
        "stage": stage,
        "agent": "claude",
        "model": model,
        "provider_endpoint": endpoint,
        "execution_id": execution_id,
        "started_at": started_at,
        "completed_at": datetime.now(UTC).isoformat(),
        "duration_ms": round((time.monotonic() - started) * 1000),
        "input_hash": _hash({"prompt": prompt, "stage": stage}),
        "schema_hash": _hash(schema),
        "output_hash": _hash(output),
        "usage": {
            k: v
            for k, v in usage.items()
            if k
            in {
                "input_tokens",
                "output_tokens",
                "cache_read_input_tokens",
                "cache_creation_input_tokens",
            }
            and isinstance(v, int)
        },
        "total_cost_usd": envelope.get("total_cost_usd"),
    }
    return output, provenance


def _material_sandbox_setup(
    material: dict, extra: dict[str, object] | None = None
) -> Callable[[Path], None]:
    fulltext = material.get("parsed_markdown") or ""
    if material.get("file_bytes"):
        pages, parsed = parse_source_bytes(
            material.get("file_name") or "source.txt", bytes(material["file_bytes"])
        )
        if not fulltext:
            fulltext = parsed
    else:
        pages = None
    metadata = {
        "material_id": material["material_id"],
        "domain_code": material["domain_code"],
        "material_type": material["material_type"],
        "title": material.get("title") or "",
        "source_uri": material.get("source_uri") or "",
    }

    def _setup(work_dir: Path) -> None:
        build_readonly_sandbox(
            work_dir, metadata=metadata, fulltext=fulltext, pages=pages, extra_files=extra
        )

    return _setup


def run_material_pipeline(
    material: dict,
    domain_info: dict,
    settings: dict,
    *,
    instruction: str | None = None,
    runner: Callable[..., tuple[dict, dict]] = invoke_claude_sandbox,
    progress_cb: Callable[[str], None] | None = None,
) -> tuple[dict, dict, list[dict]]:
    """Extract/revise orthogonal 3-layer asset and run independent precision/recall audit."""
    provenances: list[dict] = []
    if progress_cb:
        progress_cb(
            "解析素材并执行三层结构化抽取" if not instruction else "按人工修订意见重生成三层草稿"
        )

    extra: dict[str, object] = {}
    if instruction and material.get("three_layer_draft"):
        extra["current_draft.json"] = material["three_layer_draft"]

    base_prompt = (
        f"你是 MaterialBrain（MB）材料科学知识抽取专家。请使用只读工具（Read/Grep/Glob）查看 `source/metadata.json`、`source/fulltext.md` 与 `source/pages/page-*.md`。\n"
        f"目标领域：{domain_info['name']}（{domain_info.get('description', '')}）；关注重点：{domain_info.get('focus_hints', '')}。\n"
        f"素材类型：{material['material_type']}。\n"
        "请抽取正交三层架构信息并严格满足 JSON Schema：\n"
        "1. L1 `study_units`：至少 1 个研究/技术单元，含 unit_id、ordinal、question、design、summary、limit_text、samples（sample_id、name、role、composition）。\n"
        "2. L2 `measurements`：定量实测记录，绑定 unit_id、sample_id、metric、value_text、unit、conditions、baseline_delta（同组对照差值，无则留空）和至少 1 个 locator_id。\n"
        "3. L2 `findings`：科学结论与判断，绑定 unit_id、relation_to_l1、statement、conditions、assessment（未独立核实默认 unassessed）、measurement_ids 和至少 1 个 locator_id。\n"
        "4. L3 `locators`：原文锚点（locator_id、正整数 page、section、原文 quote、evidence_role）。\n"
        "严禁产生孤立 L2 记录或悬空 locator_id。"
    )
    if instruction:
        base_prompt += (
            "\n\n【人工修订要求】请先读取 `source/current_draft.json`，保留未受影响且正确的结构，严格按以下人工意见进行修订：\n"
            + instruction.strip()
        )

    draft, prov1 = runner(
        base_prompt,
        THREE_LAYER_SCHEMA,
        _material_sandbox_setup(material, extra),
        settings,
        stage="material_extract",
    )
    provenances.append(prov1)

    closure_errors = validate_three_layer(draft)
    if closure_errors:
        if progress_cb:
            progress_cb("检测到三层引用未闭合，正在自动修复")
        repair_extra = {**extra, "invalid_draft.json": draft}
        repair_prompt = (
            "你上一轮生成的 `source/invalid_draft.json` 未通过确定性引用闭合校验：\n"
            + "\n".join(f"- {e}" for e in closure_errors)
            + "\n请结合 `source/fulltext.md` 修复上述闭合错误，输出完整合法的三层 JSON。"
        )
        draft, prov_fix = runner(
            repair_prompt,
            THREE_LAYER_SCHEMA,
            _material_sandbox_setup(material, repair_extra),
            settings,
            stage="material_closure_repair",
        )
        provenances.append(prov_fix)
        closure_errors = validate_three_layer(draft)
        if closure_errors:
            raise AgentExecutionError(
                "CLOSURE_INVALID", "三层结构校验未通过: " + "；".join(closure_errors[:3])
            )

    if progress_cb:
        progress_cb("独立回源核验抽取准确率（Precision）与召回率（Recall）")

    audit_prompt = (
        "你是独立的材料科学审校员。请使用只读工具（Read/Grep/Glob）对照原素材 `source/fulltext.md`、`source/pages/page-*.md` 与抽取草稿 `source/extracted_draft.json`，逐条回源核验：\n"
        "1. 评估 precision_rate（0~1）：抽取出的测量数值、单位、条件、样品归属与判断忠实于原文的比例；指出任何存疑项到 flagged_items。\n"
        "2. 评估 recall_rate（0~1）：原素材核心实验结果与关键结论被覆盖的比例；指出遗漏的重要实验或结论到 missed_candidates。\n"
        "3. 用中文给出简明 summary。"
    )
    audit_raw, prov2 = runner(
        audit_prompt,
        AUDIT_REPORT_SCHEMA,
        _material_sandbox_setup(material, {"extracted_draft.json": draft}),
        settings,
        stage="material_audit",
    )
    provenances.append(prov2)
    audit_errors = validate_audit_report(audit_raw)
    if audit_errors:
        raise AgentExecutionError(
            "AUDIT_INVALID", "核验报告格式无效: " + "；".join(audit_errors[:3])
        )

    audit_report = {"schema_valid": True, "closure_errors": [], **audit_raw}
    return draft, audit_report, provenances


def run_rd_plan_pipeline(
    task: dict,
    domain_info: dict,
    domain_materials: list[dict],
    settings: dict,
    *,
    instruction: str | None = None,
    runner: Callable[..., tuple[dict, dict]] = invoke_claude_sandbox,
    progress_cb: Callable[[str], None] | None = None,
) -> tuple[dict, list[dict]]:
    """Design or revise an experimental R&D plan and auto-generate generated_title from goal_input."""
    if progress_cb:
        progress_cb(
            "检索同领域已确认三层资产并拟定标题与实验方案"
            if not instruction
            else "按人工意见修订研发方案"
        )

    knowledge_pack = [
        {
            "material_id": m["material_id"],
            "title": m["title"],
            "material_type": m["material_type"],
            "three_layer": m.get("three_layer_draft"),
        }
        for m in domain_materials
    ]

    def _setup(work_dir: Path) -> None:
        extra: dict[str, object] = {"domain_materials.json": knowledge_pack}
        if instruction and task.get("plan_draft"):
            extra["current_plan.json"] = task["plan_draft"]
        build_readonly_sandbox(
            work_dir,
            metadata={"task_id": task["task_id"], "domain_code": task["domain_code"]},
            fulltext=f"# 研发目标\n\n{task['goal_input']}\n",
            extra_files=extra,
        )

    prompt = (
        f"你是 MaterialBrain（MB）材料研发方案设计专家。目标领域：{domain_info['name']}（{domain_info.get('description', '')}）。\n"
        "请使用只读工具（Read/Grep/Glob）读取 `source/fulltext.md`（研发目标）以及 `source/domain_materials.json`（同领域已确认的三层结构化素材）。\n"
        "完成以下输出：\n"
        "1. 根据研发目标自动提炼一个简明专业的中文任务标题 `generated_title`（10–30 字）；\n"
        "2. 提出明确科学/工程假设 `hypothesis`，并在 `evidence_citations` 中准确引用 `material_id` 与 `item_id`（measurement_id 或 finding_id）；\n"
        "3. 在 `experimental_matrix` 给出对照与候选样品配方/工艺矩阵；\n"
        "4. 明确 `test_protocol`、`success_criteria`（指标、目标值、单位、测试方法）与 `risk_boundaries`。"
    )
    if instruction:
        prompt += (
            "\n\n【人工修订要求】请先读取 `source/current_plan.json`，严格按以下人工意见修订方案：\n"
            + instruction.strip()
        )

    plan, prov = runner(prompt, RD_PLAN_SCHEMA, _setup, settings, stage="rd_plan")
    errs = validate_rd_plan(plan)
    if errs:
        raise AgentExecutionError("RD_PLAN_INVALID", "研发方案结构校验失败: " + "；".join(errs[:3]))
    return plan, [prov]


def run_rd_feedback_pipeline(
    task: dict,
    domain_info: dict,
    settings: dict,
    *,
    runner: Callable[..., tuple[dict, dict]] = invoke_claude_sandbox,
    progress_cb: Callable[[str], None] | None = None,
) -> tuple[dict, dict, str, list[dict]]:
    """Evaluate experimental feedback and produce a new 3-layer experiment_record material + audit."""
    provenances: list[dict] = []
    if progress_cb:
        progress_cb("评估实验回流结果并生成三层实验记录素材")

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

    prompt = (
        f"你是 MaterialBrain（MB）研发数据分析专家。领域：{domain_info['name']}。\n"
        "请使用只读工具读取 `source/fulltext.md`（包含研发目标、锁定方案与本次实验回流实测数据）。\n"
        "完成两件事：\n"
        "1. 评估本次实验对目标的达成度（achieved / partial / not_achieved）、evaluation_summary 与 next_iteration_advice；\n"
        "2. 将本次锁定方案与回流实测整理为一篇完整的三层结构化新素材 `new_material`（用于沉淀进素材库），要求严格通过三层引用闭合。"
    )
    eval_out, prov1 = runner(prompt, RD_FEEDBACK_EVAL_SCHEMA, _setup, settings, stage="rd_feedback")
    provenances.append(prov1)
    errs = validate_rd_feedback_eval(eval_out)
    if errs:
        raise AgentExecutionError(
            "RD_FEEDBACK_INVALID", "回流生成的新素材结构未闭合: " + "；".join(errs[:3])
        )

    if progress_cb:
        progress_cb("核验新生成实验记录素材的准确率与召回率")

    new_material_draft = eval_out["new_material"]

    def _audit_setup(work_dir: Path) -> None:
        build_readonly_sandbox(
            work_dir,
            metadata={"task_id": task["task_id"], "origin": "rd_loop"},
            fulltext=combined_md,
            extra_files={"extracted_draft.json": new_material_draft},
        )

    audit_prompt = (
        "请使用只读工具对照 `source/fulltext.md`（原始实验方案与回流记录）与 `source/extracted_draft.json`（新生成的实验记录三层草稿），"
        "核验 precision_rate、recall_rate、flagged_items 与 missed_candidates。"
    )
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
