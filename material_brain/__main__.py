"""CLI entrypoint for MB (MaterialBrain)."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
from pathlib import Path

from . import agent, curated_fusion, db, eval_replay, modeling, parser, schemas, seed

DEFAULT_RSI_STATE_PATH = Path.home() / ".cache" / "material-brain" / "comprehension-rsi-state.json"


def build_parser() -> argparse.ArgumentParser:
    arg_parser = argparse.ArgumentParser(description="MB (MaterialBrain) 材料研发双闭环智脑系统")
    commands = arg_parser.add_subparsers(dest="command", required=True)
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

    ref_audit = commands.add_parser(
        "refusion-audit", help="自检 curated Excel 与库内双源融合覆盖度"
    )
    ref_audit.add_argument("--excel", required=True, dest="excel_path")
    ref_audit.add_argument("--domain", default="separator-coating", dest="domain_code")
    ref_audit.add_argument("--json", action="store_true", dest="as_json")

    ref_run = commands.add_parser("refusion-run", help="批量执行双源重融并记录前后对比指标")
    ref_run.add_argument("--excel", required=True, dest="excel_path")
    ref_run.add_argument("--domain", default="separator-coating", dest="domain_code")
    ref_run.add_argument("--si-dir", default=None, dest="si_dir")
    ref_run.add_argument("--material-id", action="append", default=None, dest="material_ids")
    ref_run.add_argument("--all-matched", action="store_true", dest="all_matched")
    ref_run.add_argument("--mode", default="fast", choices=["fast", "thorough"], dest="refine_mode")
    ref_run.add_argument("--concurrency", type=int, default=3)
    ref_run.add_argument("--export-bundle", default=None, dest="export_bundle")
    ref_run.add_argument("--dry-run", action="store_true", dest="dry_run")

    ref_apply = commands.add_parser("refusion-apply", help="校验 SHA256 并幂等回写双源重融 JSON 包")
    ref_apply.add_argument("--bundle", required=True, dest="bundle_path")
    ref_apply.add_argument("--actor", default="system-refusion")

    model_audit = commands.add_parser(
        "model-audit", help="运行领域存量可建模性诊断与 RAS 标签置换审计"
    )
    model_audit.add_argument("--domain", required=True, dest="domain_code")
    model_audit.add_argument("--metric", default="", dest="metric")
    model_audit.add_argument("--json", action="store_true", dest="as_json")

    eval_freeze_cmd = commands.add_parser(
        "eval-freeze", help="从已确认素材冻结离线金标准评测集 JSON"
    )
    eval_freeze_cmd.add_argument("--domain", required=True, dest="domain_code")
    eval_freeze_cmd.add_argument("--name", required=True)
    eval_freeze_cmd.add_argument("--output", required=True, dest="output_path")
    eval_freeze_cmd.add_argument(
        "--material-id", action="append", default=None, dest="material_ids"
    )
    eval_freeze_cmd.add_argument("--from-upgraded", action="store_true", dest="from_upgraded")
    eval_freeze_cmd.add_argument("--limit", type=int, default=15)

    eval_replay_cmd = commands.add_parser(
        "eval-replay", help="只读重放金标准评测集并计算配对 1-SE 与 Recall Floor 门控"
    )
    eval_replay_cmd.add_argument("--benchmark", required=True, dest="benchmark_path")
    eval_replay_cmd.add_argument("--output", default=None, dest="output_path")
    eval_replay_cmd.add_argument("--baseline", default=None, dest="baseline_path")
    eval_replay_cmd.add_argument(
        "--extract-mode",
        default=None,
        choices=list(agent.ALLOWED_EXTRACT_MODES),
        dest="extract_mode",
    )
    eval_replay_cmd.add_argument(
        "--refine-mode", default="fast", choices=["fast", "thorough"], dest="refine_mode"
    )
    eval_replay_cmd.add_argument("--model", default=None, dest="model_override")
    eval_replay_cmd.add_argument("--dry-run", action="store_true", dest="dry_run")

    rsi_check_cmd = commands.add_parser(
        "rsi-check", help="检查科学认知理解黑匣子水位线、HITL 修订与慢性自愈退化，或推进水位线"
    )
    rsi_check_cmd.add_argument("--domain", default="", dest="domain_code")
    rsi_check_cmd.add_argument("--state", default=None, dest="state_path")
    rsi_check_cmd.add_argument("--json", action="store_true", dest="as_json")
    rsi_check_cmd.add_argument("--mark-processed", default=None, dest="mark_processed")
    rsi_check_cmd.add_argument(
        "--status",
        default="clean_skip",
        choices=["clean_skip", "pr_ready", "rejected", "blocked"],
    )
    rsi_check_cmd.add_argument("--pr-url", default="", dest="pr_url")
    rsi_check_cmd.add_argument("--metrics", default=None, dest="metrics_json")
    return arg_parser


def main(argv: list[str] | None = None) -> None:
    arg_parser = build_parser()
    args = arg_parser.parse_args(argv)

    if args.command == "init":
        with db.connect() as conn:
            db.init_schema(conn)
            conn.commit()
    elif args.command == "account":
        password = os.environ.get("MATERIALSPACE_PASSWORD") or getpass.getpass("密码: ")
        if not args.username.strip() or not password:
            arg_parser.error("账号与密码必填")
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
    elif args.command == "refusion-audit":
        with db.connect() as conn:
            report = curated_fusion.audit_fusion_coverage(
                conn,
                Path(args.excel_path).expanduser(),
                domain_code=args.domain_code,
            )
        if args.as_json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            print(
                f"refusion-audit({report['domain_code']}): excel_papers={report['excel_papers']}, "
                f"healthy={report['healthy_fused_count']}, "
                f"unfused={len(report['unfused_materials'])}, "
                f"warnings={len(report['fused_with_warnings'])}, "
                f"unmatched={len(report['unmatched_in_excel'])}"
            )
    elif args.command == "refusion-run":
        result = curated_fusion.run_refusion_batch(
            db.connect,
            Path(args.excel_path).expanduser(),
            domain_code=args.domain_code,
            si_dir=Path(args.si_dir).expanduser() if args.si_dir else None,
            material_ids=args.material_ids,
            only_unfused=not args.all_matched,
            refine_mode=args.refine_mode,
            concurrency=args.concurrency,
            export_bundle=Path(args.export_bundle).expanduser() if args.export_bundle else None,
            dry_run=args.dry_run,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif args.command == "refusion-apply":
        with db.connect() as conn:
            stats = curated_fusion.apply_refusion_bundle(
                conn,
                Path(args.bundle_path).expanduser(),
                actor=args.actor,
            )
        print(json.dumps(stats, ensure_ascii=False, indent=2))
    elif args.command == "model-audit":
        with db.connect() as conn:
            report = modeling.audit_domain_modeling(
                conn,
                args.domain_code,
                metric=args.metric,
            )
        if args.as_json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            r = report["readiness"]
            print(
                f"model-audit({report['domain_code']}): materials={r['n_materials']}, "
                f"samples={r['n_samples']}, modelable={len(r['modelable_metrics'])}, "
                f"ingredients_cov={r['ingredients_coverage_rate']:.0%}, "
                f"process_cov={r['process_params_coverage_rate']:.0%}"
            )
            for item in report["audits"]:
                status = "PASS" if item["procedure_audit_passed"] else "WITHHELD"
                sp = item.get("oof_spearman")
                perm_sp = item.get("perm_mean_spearman")
                if sp is not None and perm_sp is not None:
                    print(
                        f"  - {item['metric']} [{item['direction']}]: {status} "
                        f"(model={item.get('winning_model')}, n={item['n_samples']}/{item['n_papers']}p, "
                        f"spearman={sp:.3f}, ndcg10={item.get('oof_ndcg10', 0.0):.3f}, perm={perm_sp:.3f})"
                    )
                else:
                    print(
                        f"  - {item['metric']} [{item['direction']}]: {status} "
                        f"({item.get('reason', item.get('status'))})"
                    )
    elif args.command == "eval-freeze":
        with db.connect() as conn:
            payload = eval_replay.freeze_gold_benchmark(
                conn,
                domain_code=args.domain_code,
                name=args.name,
                output_path=Path(args.output_path).expanduser(),
                material_ids=args.material_ids,
                from_upgraded=args.from_upgraded,
                limit=args.limit,
            )
        print(
            json.dumps(
                {
                    "name": payload["name"],
                    "domain_code": payload["domain_code"],
                    "item_count": payload["item_count"],
                    "benchmark_sha256": payload["benchmark_sha256"],
                    "output_path": str(Path(args.output_path).expanduser()),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    elif args.command == "eval-replay":
        with db.connect() as conn:
            report = eval_replay.run_eval_replay(
                conn,
                Path(args.benchmark_path).expanduser(),
                output_path=Path(args.output_path).expanduser() if args.output_path else None,
                baseline_path=Path(args.baseline_path).expanduser() if args.baseline_path else None,
                extract_mode=args.extract_mode,
                refine_mode=args.refine_mode,
                model_override=args.model_override,
                dry_run=args.dry_run,
            )
        print(json.dumps(report, ensure_ascii=False, indent=2))
    elif args.command == "rsi-check":
        state_path = (
            Path(args.state_path).expanduser() if args.state_path else DEFAULT_RSI_STATE_PATH
        )
        if args.mark_processed:
            parsed_metrics = None
            if args.metrics_json:
                parsed_metrics = json.loads(args.metrics_json)
            state = eval_replay.mark_rsi_processed(
                state_path,
                watermark_ts=args.mark_processed,
                status=args.status,
                pr_url=args.pr_url,
                metrics=parsed_metrics,
            )
            print(json.dumps(state, ensure_ascii=False, indent=2))
        else:
            with db.connect() as conn:
                digest = eval_replay.build_comprehension_digest(
                    conn,
                    domain_code=args.domain_code,
                    state_path=state_path,
                )
            if args.as_json:
                print(json.dumps(digest, ensure_ascii=False, indent=2))
            else:
                print(
                    f"rsi-check(domain={digest['domain_code'] or 'all'}): "
                    f"needs_rsi={digest['needs_rsi']}, "
                    f"blocked_by_open_pr={digest['blocked_by_open_pr']}, "
                    f"hitl={digest['hitl_revision_count']}, "
                    f"failed={digest['failed_run_count']}, "
                    f"blocking={digest['blocking_material_count']}, "
                    f"auto_refined={digest['auto_refined_count']}, "
                    f"chronic_refine={digest['chronic_refine_regression']}"
                )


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
