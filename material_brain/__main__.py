"""CLI entrypoint for MB (MaterialBrain)."""

from __future__ import annotations

import argparse
import getpass
import os
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

from . import db, legacy_import, parser, schemas, seed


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
    batch_cmd.add_argument("--excel-hints", default="")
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
    elif args.command == "serve":
        from waitress import serve as run_waitress

        from .web import create_app
        from .worker import AgentWorker

        worker = AgentWorker(db.connect).start()
        try:
            run_waitress(create_app(), host=args.host, port=args.port)
        finally:
            worker.stop()


def _load_excel_hints(xlsx_path: Path) -> dict[str, str]:
    """Load per-filename sample/metric hints from an Excel workbook via stdlib zipfile."""
    if not xlsx_path.is_file():
        return {}
    ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    with zipfile.ZipFile(xlsx_path) as zf:
        strings: list[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            ss_root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            strings = [
                "".join(t.text or "" for t in si.findall(".//m:t", ns))
                for si in ss_root.findall("m:si", ns)
            ]
        sheet_names = sorted(
            n for n in zf.namelist() if n.startswith("xl/worksheets/sheet") and n.endswith(".xml")
        )
        if not sheet_names:
            return {}
        sheet = ET.fromstring(zf.read(sheet_names[0]))
        rows: list[dict[str, str]] = []
        for row in sheet.findall(".//m:sheetData/m:row", ns):
            r_dict: dict[str, str] = {}
            for c in row.findall("m:c", ns):
                col = "".join(ch for ch in c.attrib["r"] if ch.isalpha())
                t = c.attrib.get("t")
                v_el = c.find("m:v", ns)
                is_el = c.find("m:is", ns)
                if t == "s" and v_el is not None:
                    val = strings[int(v_el.text or 0)]
                elif t == "inlineStr" and is_el is not None:
                    val = "".join(x.text or "" for x in is_el.findall(".//m:t", ns))
                elif v_el is not None:
                    val = v_el.text or ""
                else:
                    val = ""
                r_dict[col] = val.strip()
            rows.append(r_dict)
    if len(rows) < 2:
        return {}
    headers = rows[0]
    fname_col = next((k for k, v in headers.items() if "file name" in v.lower()), "A")
    grouped: dict[str, list[str]] = {}
    for r in rows[1:]:
        fname = r.get(fname_col, "").strip()
        if not fname:
            continue
        items = [
            f"{headers.get(k, k)}={v}"
            for k, v in r.items()
            if k != fname_col and v not in ("", "/", "N/A", "NA", "-")
        ]
        if items:
            grouped.setdefault(fname, []).append("; ".join(items[:14]))
    return {
        fn: "历史表格线索（可能存在录入错误，仅作漏项参考，一切以原文为准）：\n"
        + "\n".join(f"- 行 {idx}: {line}" for idx, line in enumerate(lines[:10], start=1))
        for fn, lines in grouped.items()
    }


def _run_batch_import(args) -> dict[str, int]:
    src_dir = Path(args.source_dir).expanduser()
    if not src_dir.is_dir():
        raise SystemExit(f"目录不存在: {src_dir}")
    hints_map = _load_excel_hints(Path(args.excel_hints).expanduser()) if args.excel_hints else {}
    pdfs = sorted(p for p in src_dir.iterdir() if p.is_file() and p.suffix.lower() == ".pdf")
    if args.limit and args.limit > 0:
        pdfs = pdfs[: args.limit]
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
        for pdf_path in pdfs:
            try:
                raw = pdf_path.read_bytes()
                sha = parser.sha256_bytes(raw)
                if sha in existing_shas:
                    stats["skipped_dup"] += 1
                    continue
                _, parsed_md = parser.parse_source_bytes(pdf_path.name, raw)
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
                )
                run_opts: dict[str, str] = {"refine_mode": args.mode}
                if pdf_path.name in hints_map:
                    run_opts["reference_hints"] = hints_map[pdf_path.name]
                db.enqueue_run(
                    conn,
                    "material_extract",
                    mat["material_id"],
                    mat["revision"],
                    args.actor,
                    run_options=run_opts,
                )
                existing_shas.add(sha)
                stats["queued"] += 1
            except Exception:
                stats["failed"] += 1
        conn.commit()
    return stats


if __name__ == "__main__":
    main()
