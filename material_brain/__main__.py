"""CLI entrypoint for MB (MaterialBrain)."""

from __future__ import annotations

import argparse
import getpass
import os

from . import db, legacy_import, seed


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
    elif args.command == "serve":
        from waitress import serve as run_waitress

        from .web import create_app
        from .worker import AgentWorker

        worker = AgentWorker(db.connect).start()
        try:
            run_waitress(create_app(), host=args.host, port=args.port)
        finally:
            worker.stop()


if __name__ == "__main__":
    main()
