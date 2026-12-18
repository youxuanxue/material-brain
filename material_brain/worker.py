"""PostgreSQL-backed background worker executing Agent runs with revision fencing."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable

from psycopg.types.json import Jsonb

from . import agent, db

logger = logging.getLogger(__name__)


def process_next_run(
    conn_factory: Callable = db.connect,
    *,
    runner: Callable[..., tuple[dict, dict]] = agent.invoke_claude_sandbox,
) -> bool:
    """Claim one queued agent_run, execute it outside the lock, and commit with revision fencing."""
    with conn_factory() as conn:
        db.recover_stale_runs(conn, stale_seconds=2100)
        run = conn.execute(
            """
            UPDATE agent_runs
               SET state = 'running', started_at = clock_timestamp(), stage_detail = '准备沙箱执行'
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
    if not run:
        return False

    def _update_stage(text: str) -> None:
        with conn_factory() as c:
            c.execute(
                "UPDATE agent_runs SET stage_detail = %s WHERE run_id = %s", (text, run["run_id"])
            )
            c.commit()

    try:
        with conn_factory() as conn:
            settings = db.load_model_settings(conn, include_secret=True)
            kind = run["target_kind"]
            target_id = run["target_id"]
            if kind == "material_extract":
                material = db.get_material(conn, target_id)
                domain_info = db.get_domain(conn, material["domain_code"])
            elif kind == "rd_plan":
                task = db.get_rd_task(conn, target_id)
                domain_info = db.get_domain(conn, task["domain_code"])
                domain_materials = db.list_confirmed_domain_materials(conn, task["domain_code"])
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
                runner=runner,
                progress_cb=_update_stage,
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
                       SET state = 'succeeded', stage_detail = '已完成抽取与核验，等待人工确认',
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
                instruction=run["instruction"] or None,
                runner=runner,
                progress_cb=_update_stage,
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
                       SET state = 'succeeded', stage_detail = '已生成任务标题与研发方案，等待人工确认锁定',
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
                       SET state = 'succeeded', stage_detail = '已完成评估并生成实验记录新素材，等待人工确认入库',
                           provenance = %s, completed_at = clock_timestamp()
                     WHERE run_id = %s
                    """,
                    (Jsonb(provenances), run["run_id"]),
                )
                conn.commit()
    except (agent.AgentExecutionError, KeyError, LookupError, ValueError, OSError) as exc:
        code = exc.code if isinstance(exc, agent.AgentExecutionError) else "AGENT_ERROR"
        msg = str(exc)
        logger.warning("Agent run %s failed: %s", run["run_id"], msg)
        with conn_factory() as conn:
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
    return True


class AgentWorker:
    """Background daemon polling PostgreSQL agent_runs."""

    def __init__(self, conn_factory: Callable = db.connect, poll_interval: float = 0.5):
        self.conn_factory = conn_factory
        self.poll_interval = poll_interval
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> AgentWorker:
        if self._thread and self._thread.is_alive():
            return self
        with self.conn_factory() as conn:
            db.recover_stale_runs(conn, stale_seconds=None)
            conn.commit()
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="mb-worker", daemon=True)
        self._thread.start()
        return self

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=timeout)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                worked = process_next_run(self.conn_factory)
                if not worked:
                    self._stop.wait(self.poll_interval)
            except Exception:
                logger.exception("Worker loop error")
                self._stop.wait(1.0)
