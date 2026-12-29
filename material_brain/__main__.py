"""CLI entrypoint for MB (MaterialBrain)."""

from __future__ import annotations

import argparse
import getpass
import os
import sys
from pathlib import Path

from . import db, parser, schemas, seed


def main() -> None:
    parser = argparse.ArgumentParser(description="MB (MaterialBrain) 材料研发双闭环智脑系统")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="初始化数据库表、序列与默认领域")
    account = commands.add_parser("account", help="创建或更新实例账号")
    account.add_argument("username")
    seed_cmd = commands.add_parser("seed-demo", help="写入待核对样本与演示研发任务")
    seed_cmd.add_argument("--actor", default="researcher")
    batch_cmd = commands.add_parser("batch-import", help="批量导入目录 PDF 至素材库并入队异步解析")
    batch_cmd.add_argument("--dir", required=True, dest="source_dir")
    batch_cmd.add_argument("--domain", required=True, dest="domain_code")
    batch_cmd.add_argument("--material-type", default="paper", choices=list(schemas.MATERIAL_TYPES))
    batch_cmd.add_argument("--mode", default="fast", choices=["fast", "thorough"])
    batch_cmd.add_argument("--limit", type=int, default=0)
    batch_cmd.add_argument("--actor", default="researcher")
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
    elif args.command == "batch-import":
        stats = _run_batch_import(args)
        print(
            f"batch-import: queued={stats['queued']}, linked_existing={stats['linked_existing']}, "
            f"skipped_dup={stats['skipped_dup']}, failed={stats['failed']}"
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


def _run_batch_import(args) -> dict[str, int]:
    src_dir = Path(args.source_dir).expanduser()
    if not src_dir.is_dir():
        raise SystemExit(f"目录不存在: {src_dir}")
    corpus = parser.discover_pdf_corpus(src_dir)
    pairs = list(corpus.values())
    if args.limit and args.limit > 0:
        pairs = pairs[: args.limit]
    stats = {"queued": 0, "linked_existing": 0, "skipped_dup": 0, "failed": 0}
    with db.connect() as conn:
        db.init_schema(conn)
        db.get_domain(conn, args.domain_code)
        for pair in pairs:
            pdf_path = pair["main"]
            si_path = pair.get("si")
            if pdf_path is None:
                continue
            try:
                raw = pdf_path.read_bytes()
                sha = parser.sha256_bytes(raw)
                existing = db.find_active_material_by_sha(conn, sha)
                if existing is not None:
                    existing_domains = existing.get("domain_codes") or [existing["domain_code"]]
                    if args.domain_code in existing_domains:
                        stats["skipped_dup"] += 1
                    else:
                        db.attach_material_domain(
                            conn, existing["material_id"], args.domain_code, args.actor
                        )
                        conn.commit()
                        stats["linked_existing"] += 1
                    continue
                main_pages, parsed_md = parser.parse_source_bytes(pdf_path.name, raw)
                ref_payload: dict | None = None
                if si_path is not None:
                    si_pages, _ = parser.parse_source_bytes(si_path.name, si_path.read_bytes())
                    _, parsed_md, si_pages_list, main_count = parser.merge_main_and_si_pages(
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
                conn.commit()
                stats["queued"] += 1
            except Exception as exc:
                conn.rollback()
                print(f"batch-import failed ({pdf_path.name}): {exc}", file=sys.stderr)
                stats["failed"] += 1
    return stats


if __name__ == "__main__":
    main()
