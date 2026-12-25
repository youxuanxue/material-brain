"""CLI entrypoint for MB (MaterialBrain)."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
from pathlib import Path

from . import db, dual_import, legacy_import, parser, schemas, seed


def main() -> None:
    parser = argparse.ArgumentParser(description="MB (MaterialBrain) 材料研发双闭环智脑系统")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="初始化数据库表、序列与默认领域")
    account = commands.add_parser("account", help="创建或更新实例账号")
    account.add_argument("username")
    seed_cmd = commands.add_parser("seed-demo", help="写入待核对样本与演示研发任务")
    seed_cmd.add_argument("--actor", default="researcher")
    imp_cmd = commands.add_parser(
        "import-legacy-20", help="从旧 MaterialSpace PostgreSQL 无损导入 20 篇论文与 PDF"
    )
    imp_cmd.add_argument("--legacy-dsn", required=True)
    imp_cmd.add_argument("--actor", default="researcher")
    norm_cmd = commands.add_parser(
        "normalize-legacy", help="归一化历史素材指标名称并补齐文献元数据"
    )
    norm_cmd.add_argument("--dry-run", action="store_true")
    batch_cmd = commands.add_parser("batch-import", help="批量导入目录 PDF 至素材库并入队异步解析")
    batch_cmd.add_argument("--dir", required=True, dest="source_dir")
    batch_cmd.add_argument("--domain", required=True, dest="domain_code")
    batch_cmd.add_argument("--material-type", default="paper", choices=list(schemas.MATERIAL_TYPES))
    batch_cmd.add_argument("--mode", default="fast", choices=["fast", "thorough"])
    batch_cmd.add_argument("--limit", type=int, default=0)
    batch_cmd.add_argument("--actor", default="researcher")

    dual_cmd = commands.add_parser(
        "dual-import", help="双源融合导入：离线整理 Excel + 原文 PDF/SI 语料库"
    )
    dual_cmd.add_argument("--excel", required=True)
    dual_cmd.add_argument("--pdf-dir", required=True)
    dual_cmd.add_argument("--domain", default="separator-coating", dest="domain_code")
    dual_cmd.add_argument("--mode", default="thorough", choices=["fast", "thorough"])
    dual_cmd.add_argument("--limit", type=int, default=0)
    dual_cmd.add_argument("--stage-only", action="store_true")
    dual_cmd.add_argument("--confirm-fallback", action="store_true")
    dual_cmd.add_argument("--dry-run", action="store_true")
    dual_cmd.add_argument("--report-json", default="")
    dual_cmd.add_argument("--actor", default="researcher")
    serve = commands.add_parser("serve", help="启动 MB Web 服务与后台 Agent Worker")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8768)
    args = parser.parse_args()

    if args.command == "init":
        with db.connect() as conn:
            db.init_schema(conn)
            conn.commit()
    elif args.command == "account":
        password = os.environ.get("MATERIALSPACE_PASSWORD") or getpass.getpass("密码: ")
        if not args.username.strip() or not password:
            parser.error("账号与密码必填")
        with db.connect() as conn:
            db.init_schema(conn)
            db.upsert_account(conn, args.username, password)
            conn.commit()
    elif args.command == "seed-demo":
        with db.connect() as conn:
            db.init_schema(conn)
            seed.seed_demo(conn, actor=args.actor)
            conn.commit()
    elif args.command == "import-legacy-20":
        with db.connect() as conn:
            db.init_schema(conn)
            imported = legacy_import.import_legacy_papers(args.legacy_dsn, conn, actor=args.actor)
            conn.commit()
        print(f"imported {len(imported)} papers: {', '.join(imported)}")
    elif args.command == "normalize-legacy":
        with db.connect() as conn:
            db.init_schema(conn)
            stats = legacy_import.normalize_legacy_materials(conn, dry_run=args.dry_run)
            if not args.dry_run:
                conn.commit()
        print(
            f"normalize-legacy ({'dry-run' if args.dry_run else 'applied'}): "
            f"scanned={stats['scanned']}, updated={stats['updated']}, "
            f"metrics_normalized={stats['metrics_normalized']}, meta_backfilled={stats['meta_backfilled']}"
        )
    elif args.command == "batch-import":
        stats = _run_batch_import(args)
        print(
            f"batch-import: queued={stats['queued']}, skipped_dup={stats['skipped_dup']}, "
            f"failed={stats['failed']}"
        )
    elif args.command == "dual-import":
        stats = _run_dual_import(args)
        print(
            f"dual-import ({'dry-run' if args.dry_run else 'applied'}): "
            f"total={stats['total_papers']}, matched={stats['matched_pdfs']}, "
            f"merged_si={stats['merged_si_pdfs']}, queued={stats['queued']}, "
            f"staged={stats['staged']}, fallback={stats['fallback_imported']}, "
            f"skipped_dup={stats['skipped_dup']}, failed={stats['failed']}, "
            f"warning_papers={stats['warning_papers']}"
        )
    elif args.command == "serve":
        from waitress import serve as run_waitress

        from .web import create_app
        from .worker import AgentWorker

        worker = AgentWorker(db.connect).start()
        try:
            run_waitress(create_app(), host=args.host, port=args.port)
        finally:
            worker.stop()


def _run_dual_import(args) -> dict:
    excel_path = Path(args.excel).expanduser()
    pdf_dir = Path(args.pdf_dir).expanduser()
    if not excel_path.is_file():
        raise SystemExit(f"Excel 文件不存在: {excel_path}")
    if not pdf_dir.is_dir():
        raise SystemExit(f"PDF 目录不存在: {pdf_dir}")

    if args.dry_run:
        stats = dual_import.run_dual_source_import(
            None,
            excel_path=excel_path,
            pdf_dir=pdf_dir,
            domain_code=args.domain_code,
            actor=args.actor,
            mode=args.mode,
            limit=args.limit,
            stage_only=args.stage_only,
            confirm_fallback=args.confirm_fallback,
            dry_run=True,
        )
    else:
        with db.connect() as conn:
            db.init_schema(conn)
            stats = dual_import.run_dual_source_import(
                conn,
                excel_path=excel_path,
                pdf_dir=pdf_dir,
                domain_code=args.domain_code,
                actor=args.actor,
                mode=args.mode,
                limit=args.limit,
                stage_only=args.stage_only,
                confirm_fallback=args.confirm_fallback,
                dry_run=False,
            )

    if args.report_json:
        report_path = Path(args.report_json).expanduser()
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(stats, ensure_ascii=False, indent=2), encoding="utf-8")
    return stats


def _run_batch_import(args) -> dict[str, int]:
    src_dir = Path(args.source_dir).expanduser()
    if not src_dir.is_dir():
        raise SystemExit(f"目录不存在: {src_dir}")
    corpus = dual_import.discover_pdf_corpus(src_dir)
    pairs = list(corpus.values())
    if args.limit and args.limit > 0:
        pairs = pairs[: args.limit]
    stats = {"queued": 0, "skipped_dup": 0, "failed": 0}
    with db.connect() as conn:
        db.init_schema(conn)
        db.get_domain(conn, args.domain_code)
        existing_shas = {
            r["file_sha256"]
            for r in conn.execute(
                "SELECT file_sha256 FROM materials WHERE status != 'deleted' AND file_sha256 != ''"
            ).fetchall()
        }
        for pair in pairs:
            pdf_path = pair["main"]
            si_path = pair.get("si")
            if pdf_path is None:
                continue
            try:
                raw = pdf_path.read_bytes()
                sha = parser.sha256_bytes(raw)
                if sha in existing_shas:
                    stats["skipped_dup"] += 1
                    continue
                main_pages, parsed_md = parser.parse_source_bytes(pdf_path.name, raw)
                ref_payload: dict | None = None
                if si_path is not None:
                    si_pages, _ = parser.parse_source_bytes(si_path.name, si_path.read_bytes())
                    _, parsed_md, si_pages_list, main_count = dual_import.merge_main_and_si_pages(
                        main_pages, si_pages, si_path.name
                    )
                    ref_payload = {
                        "si_file_name": si_path.name,
                        "main_page_count": main_count,
                        "si_pages": si_pages_list,
                    }
                mat = db.create_material(
                    conn,
                    domain_code=args.domain_code,
                    material_type=args.material_type,
                    origin_kind="upload",
                    title=pdf_path.stem,
                    source_uri="",
                    file_name=pdf_path.name,
                    file_sha256=sha,
                    file_bytes=raw,
                    parsed_markdown=parsed_md,
                    created_by=args.actor,
                    status="running",
                    reference_payload=ref_payload,
                )
                db.enqueue_run(
                    conn,
                    "material_extract",
                    mat["material_id"],
                    mat["revision"],
                    args.actor,
                    run_options={"refine_mode": args.mode},
                )
                existing_shas.add(sha)
                conn.commit()
                stats["queued"] += 1
            except Exception as exc:
                conn.rollback()
                print(f"batch-import failed ({pdf_path.name}): {exc}", file=sys.stderr)
                stats["failed"] += 1
    return stats


if __name__ == "__main__":
    main()
