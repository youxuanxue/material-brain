"""PostgreSQL-backed background worker executing Agent runs with revision fencing."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor

from psycopg.types.json import Jsonb

from . import agent, db

logger = logging.getLogger(__name__)


def _claim_next_run(
    conn_factory: Callable = db.connect,
    *,
    exclude_run_ids: set[str] | tuple[str, ...] | list[str] = (),
) -> dict | None:
    """Recover stale runs and atomically claim one queued agent_run via SKIP LOCKED."""
    with conn_factory() as conn:
        cfg = db.load_model_settings(conn, include_secret=False)
        stale_sec = max(2100, int(cfg["timeout_seconds"]) * int(cfg["max_attempts"]) + 300)
        db.recover_stale_runs(conn, stale_seconds=stale_sec, exclude_run_ids=exclude_run_ids)
        run = conn.execute(
            """
            UPDATE agent_runs
               SET state = 'running',
                   started_at = clock_timestamp(),
                   heartbeat_at = clock_timestamp(),
                   stage_detail = '正在准备执行环境'
             WHERE run_id = (
                SELECT run_id FROM agent_runs
                 WHERE state = 'queued'
                 ORDER BY run_id ASC
                 FOR UPDATE SKIP LOCKED
                 LIMIT 1
             )
            RETURNING *
            """
        ).fetchone()
        conn.commit()
    return run


def _execute_claimed_run(
    run: dict,
    conn_factory: Callable = db.connect,
    *,
    runner: Callable[..., tuple[dict, dict]] = agent.invoke_claude_sandbox,
) -> None:
    """Execute one claimed agent_run outside the DB lock and commit with revision fencing."""

    def _update_stage(text: str) -> None:
        with conn_factory() as c:
            c.execute(
                "UPDATE agent_runs SET stage_detail = %s, heartbeat_at = clock_timestamp() WHERE run_id = %s",
                (text, run["run_id"]),
            )
            c.commit()

    collected_provenances: list[dict] = []
    try:
        with conn_factory() as conn:
            settings = db.load_model_settings(conn, include_secret=True)
            kind = run["target_kind"]
            target_id = run["target_id"]
            if kind == "material_extract":
                material = db.get_material(conn, target_id, include_bytes=True)
                domain_info = db.get_domain(conn, material["domain_code"])
            elif kind == "rd_plan":
                task = db.get_rd_task(conn, target_id)
                domain_info = db.get_domain(conn, task["domain_code"])
                ref_codes = list(task.get("reference_domains") or [])
                ref_domains = db.list_domains_by_codes(conn, ref_codes)
                valid_ref_codes = [d["domain_code"] for d in ref_domains]
                domain_materials = db.list_confirmed_materials_for_domains(
                    conn, task["domain_code"], valid_ref_codes
                )
            elif kind == "rd_feedback":
                task = db.get_rd_task(conn, target_id)
                domain_info = db.get_domain(conn, task["domain_code"])
            else:
                raise agent.AgentExecutionError("UNKNOWN_RUN", f"未知任务类型: {kind}")

        if kind == "material_extract":
            draft, audit_report, provenances = agent.run_material_pipeline(
                material,
                domain_info,
                settings,
                instruction=run["instruction"] or None,
                run_options=run.get("run_options") or {},
                runner=runner,
                progress_cb=_update_stage,
                provenance_sink=collected_provenances,
            )
            with conn_factory() as conn:
                cur = conn.execute(
                    """
                    UPDATE materials
                       SET title = COALESCE(NULLIF(%s, ''), title),
                           three_layer_draft = %s,
                           audit_report = %s,
                           status = 'waiting_human',
                           error_message = '',
                           revision = revision + 1,
                           updated_at = clock_timestamp()
                     WHERE material_id = %s AND revision = %s
                    """,
                    (
                        draft.get("title", ""),
                        Jsonb(draft),
                        Jsonb(audit_report),
                        target_id,
                        run["expected_revision"],
                    ),
                )
                if cur.rowcount != 1:
                    raise agent.AgentExecutionError(
                        "STALE_REVISION", "人工已先一步修改，本次结果已作废"
                    )
                conn.execute(
                    """
                    UPDATE agent_runs
                       SET state = 'succeeded', stage_detail = '已完成内容提取与核对，等待人工确认',
                           error_code = '', error_message = '',
                           provenance = %s, completed_at = clock_timestamp()
                     WHERE run_id = %s
                    """,
                    (Jsonb(provenances), run["run_id"]),
                )
                conn.commit()

        elif kind == "rd_plan":
            plan, provenances = agent.run_rd_plan_pipeline(
                task,
                domain_info,
                domain_materials,
                settings,
                reference_domains=ref_domains,
                instruction=run["instruction"] or None,
                runner=runner,
                progress_cb=_update_stage,
                provenance_sink=collected_provenances,
            )
            with conn_factory() as conn:
                cur = conn.execute(
                    """
                    UPDATE rd_tasks
                       SET title = CASE WHEN title_customized THEN title ELSE %s END,
                           plan_draft = %s,
                           plan_status = 'waiting_human',
                           error_message = '',
                           revision = revision + 1,
                           updated_at = clock_timestamp()
                     WHERE task_id = %s AND revision = %s
                    """,
                    (
                        plan["generated_title"].strip(),
                        Jsonb(plan),
                        target_id,
                        run["expected_revision"],
                    ),
                )
                if cur.rowcount != 1:
                    raise agent.AgentExecutionError(
                        "STALE_REVISION", "人工已先一步修改方案，本次结果已作废"
                    )
                conn.execute(
                    """
                    UPDATE agent_runs
                       SET state = 'succeeded', stage_detail = '已生成实验方案，等待人工确认锁定',
                           error_code = '', error_message = '',
                           provenance = %s, completed_at = clock_timestamp()
                     WHERE run_id = %s
                    """,
                    (Jsonb(provenances), run["run_id"]),
                )
                conn.commit()

        elif kind == "rd_feedback":
            eval_out, audit_report, combined_md, provenances = agent.run_rd_feedback_pipeline(
                task,
                domain_info,
                settings,
                runner=runner,
                progress_cb=_update_stage,
                provenance_sink=collected_provenances,
            )
            new_mat = eval_out["new_material"]
            summary = {
                "goal_achieved": eval_out["goal_achieved"],
                "evaluation_summary": eval_out["evaluation_summary"],
                "next_iteration_advice": eval_out["next_iteration_advice"],
            }
            with conn_factory() as conn:
                created = db.create_material(
                    conn,
                    domain_code=task["domain_code"],
                    material_type="experiment_record",
                    origin_kind="rd_loop",
                    origin_task_id=task["task_id"],
                    title=new_mat.get("title") or f"{task['title']} — 实验记录",
                    source_uri=f"/tasks/{task['task_id']}",
                    file_name=f"{task['task_id']}-feedback.md",
                    file_sha256="",
                    file_bytes=None,
                    parsed_markdown=combined_md,
                    created_by=run["created_by"],
                    status="waiting_human",
                )
                conn.execute(
                    """
                    UPDATE materials
                       SET three_layer_draft = %s,
                           audit_report = %s,
                           status = 'waiting_human',
                           updated_at = clock_timestamp()
                     WHERE material_id = %s
                    """,
                    (Jsonb(new_mat), Jsonb(audit_report), created["material_id"]),
                )
                cur = conn.execute(
                    """
                    UPDATE rd_tasks
                       SET plan_status = 'locked',
                           iteration_summary = %s,
                           produced_material_id = %s,
                           error_message = '',
                           revision = revision + 1,
                           updated_at = clock_timestamp()
                     WHERE task_id = %s AND revision = %s
                    """,
                    (Jsonb(summary), created["material_id"], target_id, run["expected_revision"]),
                )
                if cur.rowcount != 1:
                    raise agent.AgentExecutionError(
                        "STALE_REVISION", "任务版本已变化，回流写入已取消"
                    )
                conn.execute(
                    """
                    UPDATE agent_runs
                       SET state = 'succeeded', stage_detail = '已完成实验结果分析并整理新素材，等待人工确认入库',
                           error_code = '', error_message = '',
                           provenance = %s, completed_at = clock_timestamp()
                     WHERE run_id = %s
                    """,
                    (Jsonb(provenances), run["run_id"]),
                )
                conn.commit()
    except (agent.AgentExecutionError, KeyError, LookupError, ValueError, OSError) as exc:
        code = exc.code if isinstance(exc, agent.AgentExecutionError) else "AGENT_ERROR"
        msg = str(exc)
        if isinstance(exc, agent.AgentExecutionError) and isinstance(exc.failed_provenance, dict):
            collected_provenances.append(exc.failed_provenance)
        logger.warning("Agent run %s failed: %s", run["run_id"], msg)
        with conn_factory() as conn:
            if collected_provenances:
                conn.execute(
                    """
                    UPDATE agent_runs
                       SET state = 'failed', stage_detail = '执行失败',
                           error_code = %s, error_message = %s,
                           provenance = %s, completed_at = clock_timestamp()
                     WHERE run_id = %s
                    """,
                    (code, msg, Jsonb(collected_provenances), run["run_id"]),
                )
            else:
                conn.execute(
                    """
                    UPDATE agent_runs
                       SET state = 'failed', stage_detail = '执行失败',
                           error_code = %s, error_message = %s, completed_at = clock_timestamp()
                     WHERE run_id = %s
                    """,
                    (code, msg, run["run_id"]),
                )
            if run["target_kind"] == "material_extract":
                conn.execute(
                    """
                    UPDATE materials SET status = 'failed', error_message = %s, updated_at = clock_timestamp()
                     WHERE material_id = %s AND revision = %s
                    """,
                    (msg, run["target_id"], run["expected_revision"]),
                )
            elif run["target_kind"] in ("rd_plan", "rd_feedback"):
                fallback_status = "locked" if run["target_kind"] == "rd_feedback" else "failed"
                conn.execute(
                    """
                    UPDATE rd_tasks SET plan_status = %s, error_message = %s, updated_at = clock_timestamp()
                     WHERE task_id = %s AND revision = %s
                    """,
                    (fallback_status, msg, run["target_id"], run["expected_revision"]),
                )
            conn.commit()


def process_next_run(
    conn_factory: Callable = db.connect,
    *,
    runner: Callable[..., tuple[dict, dict]] = agent.invoke_claude_sandbox,
) -> bool:
    """Claim and synchronously execute one queued agent_run (used by tests & one-shot callers)."""
    run = _claim_next_run(conn_factory)
    if not run:
        return False
    _execute_claimed_run(run, conn_factory, runner=runner)
    return True


class AgentWorker:
    """Dynamic multi-worker pool polling PostgreSQL agent_runs with runtime-configurable concurrency."""

    def __init__(
        self,
        conn_factory: Callable = db.connect,
        poll_interval: float = 0.5,
        *,
        runner: Callable[..., tuple[dict, dict]] = agent.invoke_claude_sandbox,
    ):
        self.conn_factory = conn_factory
        self.poll_interval = poll_interval
        self.runner = runner
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._executor: ThreadPoolExecutor | None = None
        self._active: set[Future] = set()
        self._active_run_ids: dict[Future, str] = {}
        self._cached_concurrency = agent.DEFAULT_WORKER_CONCURRENCY
        self._concurrency_checked_at = 0.0

    def _desired_concurrency(self) -> int:
        now = time.monotonic()
        if now - self._concurrency_checked_at >= 1.5:
            try:
                with self.conn_factory() as conn:
                    val = db.load_model_settings(conn, include_secret=False)["worker_concurrency"]
                self._cached_concurrency = max(
                    agent.MIN_WORKER_CONCURRENCY,
                    min(agent.MAX_WORKER_CONCURRENCY, int(val)),
                )
            except Exception:
                logger.warning(
                    "Failed to refresh worker_concurrency, keeping %s", self._cached_concurrency
                )
            self._concurrency_checked_at = now
        return self._cached_concurrency

    def start(self) -> AgentWorker:
        if self._thread and self._thread.is_alive():
            return self
        with self.conn_factory() as conn:
            db.recover_stale_runs(conn, stale_seconds=None)
            conn.commit()
        self._stop.clear()
        self._active.clear()
        self._active_run_ids.clear()
        self._concurrency_checked_at = 0.0
        self._executor = ThreadPoolExecutor(
            max_workers=agent.MAX_WORKER_CONCURRENCY, thread_name_prefix="mb-worker"
        )
        self._thread = threading.Thread(target=self._loop, name="mb-dispatcher", daemon=True)
        self._thread.start()
        return self

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=timeout)
        if self._executor:
            self._executor.shutdown(wait=True, cancel_futures=False)
            self._executor = None

    def _reap_finished(self) -> None:
        done = {fut for fut in self._active if fut.done()}
        for fut in done:
            self._active.discard(fut)
            self._active_run_ids.pop(fut, None)
            try:
                fut.result()
            except Exception:
                logger.exception("Worker task raised unexpected error")

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self._reap_finished()
                target = self._desired_concurrency()
                while not self._stop.is_set() and len(self._active) < target:
                    run = _claim_next_run(
                        self.conn_factory,
                        exclude_run_ids=set(self._active_run_ids.values()),
                    )
                    if not run or self._executor is None:
                        break
                    fut = self._executor.submit(
                        _execute_claimed_run, run, self.conn_factory, runner=self.runner
                    )
                    self._active.add(fut)
                    self._active_run_ids[fut] = run["run_id"]
            except Exception:
                logger.exception("Worker dispatcher loop error")
            self._stop.wait(min(self.poll_interval, 0.25) if self._active else self.poll_interval)
