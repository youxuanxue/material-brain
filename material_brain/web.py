"""Flask web application for MB (MaterialBrain)."""

from __future__ import annotations

import copy
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
from collections import OrderedDict
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlencode

from flask import Flask, Response, abort, g, redirect, render_template, request, session
from psycopg.types.json import Jsonb
from werkzeug.exceptions import HTTPException
from werkzeug.security import check_password_hash, generate_password_hash

from . import agent, db, eval_replay, export, parser, schemas

DUMMY_HASH = generate_password_hash(secrets.token_hex(24))

_PDF_PAGE_CACHE: OrderedDict[tuple[str, int], tuple[bytes, int]] = OrderedDict()
_PDF_PAGE_LOCK = threading.Lock()
_PDF_PAGE_CACHE_MAX = 64

SECTIONS = (
    ("sources", "素材库", "sources"),
    ("library", "科学库", "library"),
    ("tasks", "研发空间", "tasks"),
    ("settings", "系统配置", "settings"),
)

STATUS_LABELS = {
    "draft": "草稿",
    "running": "正在处理中",
    "waiting_human": "待人工核对",
    "confirmed": "已确认入库",
    "locked": "方案已锁定",
    "failed": "处理失败",
    "deleted": "已删除",
}

SOURCE_LABELS = {
    "db": "页面配置",
    "env": "环境变量",
    "default": "系统默认",
    "unset": "未设置",
}

EFFORT_LABELS = {
    "": "自动",
    "low": "快速",
    "medium": "均衡",
    "high": "深度",
}

GOAL_ACHIEVED_LABELS = {
    "achieved": "已达成目标",
    "partial": "部分达成",
    "not_achieved": "未达成目标",
}

EVIDENCE_QUALITY_LABELS = {
    "evidence_type": "证据类型",
    "control_adequacy": "对照充分性",
    "repeatability": "重复性",
    "variable_control": "变量控制",
    "consistency": "一致性",
    "applicability": "适用范围",
}

VAR_LABELS = {
    "{domain_name}": "领域名称",
    "{domain_description}": "领域简介",
    "{focus_hints}": "关注重点",
    "{standard_metrics}": "标准指标词表",
    "{formulation_slots}": "配方要素清单",
    "{domain_rules}": "领域专属约束",
    "{material_type}": "素材类型",
    "{closure_errors}": "待修正项清单",
}


def create_app(*, conn_factory=db.connect) -> Flask:
    app = Flask(__name__)
    with conn_factory() as conn:
        db.init_schema(conn)
        conn.commit()
        row = conn.execute(
            "SELECT signing_key FROM instance_config WHERE singleton = true"
        ).fetchone()
        app.secret_key = row["signing_key"]

    app.config.update(
        MAX_CONTENT_LENGTH=32 * 1024 * 1024,
        SEND_FILE_MAX_AGE_DEFAULT=86400,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.getenv("MATERIALSPACE_HTTPS") == "1",
        PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
    )

    static_hashes: dict[str, str] = {}
    static_dir = Path(app.static_folder or "")
    if static_dir.is_dir():
        for p in static_dir.rglob("*"):
            if p.is_file():
                rel = p.relative_to(static_dir).as_posix()
                static_hashes[rel] = hashlib.sha256(p.read_bytes()).hexdigest()[:12]

    def static_url(filename: str) -> str:
        rel = filename.lstrip("/")
        digest = static_hashes.get(rel)
        return f"/static/{rel}?v={digest}" if digest else f"/static/{rel}"

    app.jinja_env.globals["static_url"] = static_url

    def _parse_page_args(default_per_page: int, *, max_per_page: int = 200) -> tuple[int, int]:
        try:
            page = max(1, int(request.args.get("page", "1") or "1"))
        except ValueError:
            page = 1
        try:
            raw_pp = int(request.args.get("per_page", str(default_per_page)) or default_per_page)
        except ValueError:
            raw_pp = default_per_page
        per_page = raw_pp if 1 <= raw_pp <= max_per_page else default_per_page
        return page, per_page

    def _build_pagination(
        total: int,
        page: int,
        per_page: int,
        base_path: str,
        params: dict[str, object],
        per_page_choices: tuple[int, ...] = (50, 100),
    ) -> dict:
        safe_per_page = max(1, per_page)
        total_pages = max(1, (total + safe_per_page - 1) // safe_per_page)
        safe_page = min(max(1, page), total_pages)

        def make_url(target_page: int, target_pp: int) -> str:
            query_items: list[tuple[str, str]] = []
            for k, v in params.items():
                if v is None:
                    continue
                sv = str(v)
                if sv != "":
                    query_items.append((k, sv))
            query_items.append(("page", str(target_page)))
            query_items.append(("per_page", str(target_pp)))
            return f"{base_path}?{urlencode(query_items)}"

        page_nums: list[int | None] = []
        if total_pages <= 7:
            page_nums = list(range(1, total_pages + 1))
        else:
            window = sorted(
                {1, total_pages, max(1, safe_page - 1), safe_page, min(total_pages, safe_page + 1)}
            )
            prev = 0
            for num in window:
                if prev and num - prev > 1:
                    page_nums.append(None)
                page_nums.append(num)
                prev = num

        return {
            "total": total,
            "page": safe_page,
            "per_page": safe_per_page,
            "total_pages": total_pages,
            "start_item": (safe_page - 1) * safe_per_page + 1 if total else 0,
            "end_item": min(total, safe_page * safe_per_page),
            "has_prev": safe_page > 1,
            "has_next": safe_page < total_pages,
            "prev_url": make_url(safe_page - 1, safe_per_page) if safe_page > 1 else "",
            "next_url": make_url(safe_page + 1, safe_per_page) if safe_page < total_pages else "",
            "pages": [
                {"num": p, "url": make_url(p, safe_per_page), "active": p == safe_page}
                if p is not None
                else {"num": None, "url": "", "active": False}
                for p in page_nums
            ],
            "per_page_links": [
                {"size": sz, "url": make_url(1, sz), "active": sz == safe_per_page}
                for sz in per_page_choices
            ],
        }

    def conn():
        if "conn" not in g:
            g.conn = conn_factory()
        return g.conn

    def current_actor() -> str:
        return session["actor"]

    def render_page(template: str, *, area: str = "", title: str = "", **ctx):
        csrf = session.setdefault("csrf", secrets.token_urlsafe(32))
        return render_template(
            template,
            csrf=csrf,
            sections=SECTIONS,
            area=area,
            title=title,
            actor=session.get("actor"),
            status_labels=STATUS_LABELS,
            source_labels=SOURCE_LABELS,
            effort_labels=EFFORT_LABELS,
            goal_achieved_labels=GOAL_ACHIEVED_LABELS,
            var_labels=VAR_LABELS,
            material_types=schemas.MATERIAL_TYPES,
            relation_labels=schemas.RELATION_LABELS,
            assessment_labels=schemas.ASSESSMENT_LABELS,
            evidence_basis_labels=schemas.EVIDENCE_BASIS_LABELS,
            infer_evidence_basis=schemas.infer_evidence_basis,
            data_origin_labels=schemas.DATA_ORIGIN_LABELS,
            infer_data_origin=schemas.infer_data_origin,
            sample_type_labels=schemas.SAMPLE_TYPE_LABELS,
            ingredient_role_suggestions=schemas.INGREDIENT_ROLE_SUGGESTIONS,
            measurement_object_labels=schemas.MEASUREMENT_OBJECT_LABELS,
            metric_direction_labels=schemas.METRIC_DIRECTION_LABELS,
            claim_type_labels=schemas.CLAIM_TYPE_LABELS,
            test_system_type_labels=schemas.TEST_SYSTEM_TYPE_LABELS,
            evidence_quality_keys=schemas.EVIDENCE_QUALITY_KEYS,
            evidence_quality_labels=EVIDENCE_QUALITY_LABELS,
            evidence_profile_keys=schemas.EVIDENCE_PROFILE_KEYS,
            evidence_profile_labels=schemas.EVIDENCE_PROFILE_LABELS,
            audit_severity_labels=schemas.AUDIT_SEVERITY_LABELS,
            infer_metric_direction=schemas.infer_metric_direction,
            **ctx,
        )

    @app.before_request
    def _auth_and_csrf():
        if request.endpoint not in ("static", "login") and not session.get("actor"):
            return redirect("/login", code=303)
        if request.method == "POST":
            expected = session.get("csrf", "")
            supplied = request.form.get("_csrf", "")
            if not expected or not hmac.compare_digest(expected.encode(), supplied.encode()):
                abort(403, "表单已过期，请刷新页面重试")

    @app.after_request
    def _finish(response):
        if "conn" in g:
            if response.status_code < 400:
                g.conn.commit()
            else:
                g.conn.rollback()
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        if request.endpoint == "static" and response.status_code in (200, 304):
            response.headers["Cache-Control"] = "public, max-age=86400"
            if response.status_code == 200 and not response.headers.get("ETag"):
                response.add_etag()
        elif "Cache-Control" not in response.headers:
            response.headers["Cache-Control"] = "private, no-store"
        return response

    @app.teardown_request
    def _close(_exc):
        if "conn" in g:
            g.conn.close()

    @app.errorhandler(ValueError)
    def _bad_input(exc):
        return render_page("problem.html", title="请检查输入", message=str(exc), status=400), 400

    @app.errorhandler(LookupError)
    def _not_found(exc):
        return render_page("problem.html", title="未找到记录", message=str(exc), status=404), 404

    @app.errorhandler(HTTPException)
    def _http_err(exc):
        return render_page(
            "problem.html",
            title=f"请求未完成 ({exc.code})",
            message=exc.description,
            status=exc.code,
        ), exc.code

    @app.get("/")
    def home():
        return redirect("/sources")

    @app.route("/login", methods=["GET", "POST"])
    def login():
        message = ""
        name = ""
        if request.method == "POST":
            name = request.form.get("username", "").strip()
            row = (
                conn()
                .execute("SELECT password_hash FROM accounts WHERE username = %s", (name,))
                .fetchone()
            )
            valid = check_password_hash(
                row["password_hash"] if row else DUMMY_HASH, request.form.get("password", "")
            )
            if row and valid:
                session.clear()
                session.permanent = True
                session["actor"] = name
                return redirect("/sources", code=303)
            message = "账号或密码错误"
        return render_page("login.html", title="登录", message=message, username=name), (
            401 if message else 200
        )

    @app.post("/logout")
    def logout():
        session.clear()
        return redirect("/login", code=303)

    @app.route("/sources", methods=["GET", "POST"])
    def sources():
        c = conn()
        if request.method == "POST":
            domain_code = request.form.get("domain_code", "").strip()
            db.get_domain(c, domain_code)
            material_type = request.form.get("material_type", "").strip()
            if material_type not in schemas.MATERIAL_TYPES:
                raise ValueError("请选择有效的素材类型")
            title = request.form.get("title", "").strip()
            source_url = request.form.get("source_url", "").strip()
            raw_text = request.form.get("raw_text", "").strip()
            refine_mode = (
                "fast"
                if request.form.get("refine_mode", "").strip().lower() == "fast"
                else "thorough"
            )
            uploads = [f for f in request.files.getlist("file") if f and f.filename]

            if uploads:
                raw_items: list[tuple[str, bytes]] = []
                for up in uploads:
                    fname = Path(up.filename).name
                    fbytes = up.read()
                    if not fbytes:
                        raise ValueError(f"上传的文件为空: {fname}")
                    raw_items.append((fname, fbytes))
                paired_items = parser.pair_uploaded_files(raw_items)
                created_ids: list[str] = []
                linked_ids: list[str] = []
                skipped = 0
                first_dup_id = ""
                first_linked_id = ""
                for item in paired_items:
                    main_name = item["file_name"]
                    main_bytes = item["file_bytes"]
                    sha = parser.sha256_bytes(main_bytes)
                    existing = db.find_active_material_by_sha(c, sha)
                    if existing is not None:
                        existing_domains = existing.get("domain_codes") or [existing["domain_code"]]
                        if domain_code in existing_domains:
                            skipped += 1
                            if not first_dup_id:
                                first_dup_id = existing["material_id"]
                        else:
                            db.attach_material_domain(
                                c, existing["material_id"], domain_code, current_actor()
                            )
                            linked_ids.append(existing["material_id"])
                            if not first_linked_id:
                                first_linked_id = existing["material_id"]
                        continue
                    main_pages, parsed_md = parser.parse_source_bytes(main_name, main_bytes)
                    ref_payload: dict | None = None
                    if item["si_bytes"] is not None and item["si_file_name"]:
                        si_pages, _ = parser.parse_source_bytes(
                            item["si_file_name"], item["si_bytes"]
                        )
                        _, parsed_md, si_pages_list, main_count = parser.merge_main_and_si_pages(
                            main_pages, si_pages, item["si_file_name"]
                        )
                        ref_payload = {
                            "si_file_name": item["si_file_name"],
                            "main_page_count": main_count,
                            "si_pages": si_pages_list,
                        }
                    item_title = (
                        (title or Path(main_name).stem)
                        if len(paired_items) == 1
                        else Path(main_name).stem
                    )
                    mat = db.create_material(
                        c,
                        domain_code=domain_code,
                        material_type=material_type,
                        origin_kind="upload",
                        title=item_title,
                        source_uri="",
                        file_name=main_name,
                        file_sha256=sha,
                        file_bytes=main_bytes,
                        parsed_markdown=parsed_md,
                        created_by=current_actor(),
                        status="running",
                        reference_payload=ref_payload,
                    )
                    db.enqueue_run(
                        c,
                        "material_extract",
                        mat["material_id"],
                        mat["revision"],
                        current_actor(),
                        run_options={"refine_mode": refine_mode},
                    )
                    created_ids.append(mat["material_id"])

                if len(paired_items) == 1 and len(created_ids) == 1:
                    return redirect(f"/sources/{created_ids[0]}", code=303)
                if len(paired_items) == 1 and len(linked_ids) == 1:
                    return redirect(
                        f"/sources?msg=linked_existing&linked_id={first_linked_id}&target_domain={domain_code}",
                        code=303,
                    )
                if len(paired_items) == 1 and skipped == 1:
                    return redirect(f"/sources?msg=dup&dup_id={first_dup_id}", code=303)
                return redirect(
                    f"/sources?msg=batch_uploaded&queued={len(created_ids)}&linked={len(linked_ids)}&skipped={skipped}",
                    code=303,
                )

            if source_url:
                file_name, file_bytes, _, parsed_md = parser.fetch_url_source(source_url)
                file_sha = parser.sha256_bytes(file_bytes)
                source_uri = source_url
                origin_kind = "url"
                title = title or source_url
            elif raw_text:
                file_name = "pasted.md"
                file_bytes = raw_text.encode("utf-8")
                file_sha = parser.sha256_bytes(file_bytes)
                _, parsed_md = parser.parse_source_bytes(file_name, file_bytes)
                source_uri = ""
                origin_kind = "upload"
                title = title or raw_text.splitlines()[0][:60]
            else:
                raise ValueError("请上传文件、填写公开链接，或粘贴素材正文")

            existing = db.find_active_material_by_sha(c, file_sha)
            if existing is not None:
                existing_domains = existing.get("domain_codes") or [existing["domain_code"]]
                if domain_code in existing_domains:
                    return redirect(f"/sources?msg=dup&dup_id={existing['material_id']}", code=303)
                db.attach_material_domain(c, existing["material_id"], domain_code, current_actor())
                return redirect(
                    f"/sources?msg=linked_existing&linked_id={existing['material_id']}&target_domain={domain_code}",
                    code=303,
                )

            mat = db.create_material(
                c,
                domain_code=domain_code,
                material_type=material_type,
                origin_kind=origin_kind,
                title=title,
                source_uri=source_uri,
                file_name=file_name,
                file_sha256=file_sha,
                file_bytes=file_bytes,
                parsed_markdown=parsed_md,
                created_by=current_actor(),
                status="running",
            )
            db.enqueue_run(
                c,
                "material_extract",
                mat["material_id"],
                mat["revision"],
                current_actor(),
                run_options={"refine_mode": refine_mode},
            )
            return redirect(f"/sources/{mat['material_id']}", code=303)

        domain_filter = request.args.get("domain", "").strip()
        type_filter = request.args.get("type", "").strip()
        status_filter = request.args.get("status", "").strip()
        q = request.args.get("q", "").strip()
        open_new = request.args.get("new", "").strip() == "1"
        page, per_page = _parse_page_args(24)

        def _nonneg_int(raw: str) -> int:
            try:
                return max(0, int(raw))
            except ValueError:
                return 0

        page_data = db.list_materials_page(
            c,
            domain_code=domain_filter,
            material_type=type_filter,
            status=status_filter,
            query=q,
            page=page,
            per_page=per_page,
        )
        pagination = _build_pagination(
            page_data["total"],
            page_data["page"],
            page_data["per_page"],
            "/sources",
            {
                "domain": domain_filter,
                "type": type_filter,
                "status": status_filter,
                "q": q,
            },
            per_page_choices=(24, 50, 100),
        )

        all_domains = db.list_domains(c)
        target_domain_code = request.args.get("target_domain", "").strip()
        target_domain_name = next(
            (d["name"] for d in all_domains if d["domain_code"] == target_domain_code),
            target_domain_code,
        )

        return render_page(
            "sources.html",
            area="sources",
            title="素材库",
            domains=all_domains,
            materials=page_data["items"],
            pagination=pagination,
            domain_filter=domain_filter,
            type_filter=type_filter,
            status_filter=status_filter,
            q=q,
            open_new=open_new,
            msg=request.args.get("msg", "").strip(),
            deleted_id=request.args.get("deleted_id", "").strip(),
            dup_id=request.args.get("dup_id", "").strip(),
            linked_id=request.args.get("linked_id", "").strip(),
            target_domain_name=target_domain_name,
            queued_count=_nonneg_int(request.args.get("queued", "0").strip()),
            linked_count=_nonneg_int(request.args.get("linked", "0").strip()),
            skipped_count=_nonneg_int(request.args.get("skipped", "0").strip()),
        )

    @app.get("/sources/<material_id>")
    def source_detail(material_id: str):
        c = conn()
        mat = db.get_material(c, material_id)
        run = db.latest_run(c, "material_extract", material_id)
        is_pdf = bool(mat.get("is_pdf"))
        draft = mat.get("three_layer_draft") or {}
        sample_names: dict[str, str] = {}
        for u in draft.get("study_units", []):
            for s in u.get("samples", []):
                sample_names[s["sample_id"]] = s["name"]
        test_system_names: dict[str, str] = {}
        for ts in draft.get("test_systems", []):
            if isinstance(ts, dict) and ts.get("system_id"):
                test_system_names[str(ts["system_id"])] = str(ts.get("name") or ts["system_id"])
        locator_map: dict[str, dict[str, object]] = {}
        for loc in draft.get("locators", []):
            if isinstance(loc, dict) and loc.get("locator_id") and loc.get("page"):
                lid = str(loc["locator_id"])
                locator_map[lid] = {
                    "page": int(loc["page"]),
                    "section": str(loc.get("section") or "").strip(),
                    "quote": str(loc.get("quote") or "").strip(),
                }
        measurement_metrics = list(
            dict.fromkeys(
                str(m.get("metric") or "").strip()
                for m in draft.get("measurements", [])
                if isinstance(m, dict) and str(m.get("metric") or "").strip()
            )
        )
        measurement_samples = list(
            dict.fromkeys(
                sample_names.get(m.get("sample_id"), str(m.get("sample_id") or ""))
                for m in draft.get("measurements", [])
                if isinstance(m, dict) and m.get("sample_id")
            )
        )
        audit = mat.get("audit_report") or {}
        audit_has_issues = bool(
            audit
            and (
                not audit.get("schema_valid", True)
                or audit.get("flagged_items")
                or audit.get("missed_candidates")
            )
        )
        edit_mode_page = (
            mat["status"] == "confirmed"
            and bool(draft)
            and request.args.get("mode", "").strip() == "edit"
        )
        all_domains = db.list_domains(c)
        attached_codes = set(mat.get("domain_codes") or [mat["domain_code"]])
        available_domains = [d for d in all_domains if d["domain_code"] not in attached_codes]
        return render_page(
            "source_detail.html",
            area="sources",
            title=mat["title"],
            mat=mat,
            run=run,
            is_pdf=is_pdf,
            sample_names=sample_names,
            test_system_names=test_system_names,
            locator_map=locator_map,
            measurement_metrics=measurement_metrics,
            measurement_samples=measurement_samples,
            audit_has_issues=audit_has_issues,
            edit_mode_page=edit_mode_page,
            available_domains=available_domains,
            msg=request.args.get("msg", "").strip(),
        )

    @app.post("/sources/<material_id>/domains")
    def source_domains(material_id: str):
        c = conn()
        action = request.form.get("action", "attach").strip().lower()
        domain_code = request.form.get("domain_code", "").strip()
        if not domain_code:
            raise ValueError("请选择材料领域")
        if action == "detach":
            db.detach_material_domain(c, material_id, domain_code)
            return redirect(f"/sources/{material_id}?msg=domain_detached", code=303)
        if action == "attach":
            added = db.attach_material_domain(c, material_id, domain_code, current_actor())
            msg = "domain_attached" if added else "domain_already_attached"
            return redirect(f"/sources/{material_id}?msg={msg}", code=303)
        raise ValueError(f"不支持的领域关联操作: {action}")

    @app.get("/sources/<material_id>/file")
    def source_file(material_id: str):
        c = conn()
        meta = db.get_material_file_meta(c, material_id)
        if not meta.get("has_file"):
            abort(404, "该素材未附带原始二进制文件")

        raw_mode = request.args.get("raw") == "1"
        sha = str(meta.get("file_sha256") or "").strip()
        if sha:
            etag_token = f"{sha}-{'raw' if raw_mode else 'view2'}"
            if request.if_none_match.contains(etag_token):
                resp = Response(
                    status=304,
                    headers={
                        "Cache-Control": "private, max-age=3600",
                        "Accept-Ranges": "bytes",
                    },
                )
                resp.set_etag(etag_token)
                return resp

        mat = db.get_material(c, material_id, include_bytes=True)
        raw = mat.get("file_bytes")
        if not raw:
            abort(404, "该素材未附带原始二进制文件")
        data = bytes(raw)
        is_pdf = str(mat.get("file_name", "")).lower().endswith(".pdf") or data[:5] == b"%PDF-"
        if is_pdf and not raw_mode:
            data = parser.neutralize_pdf_outline_pagemode(data)
        if not sha:
            sha = parser.sha256_bytes(data)
        etag_token = f"{sha}-{'raw' if raw_mode else 'view2'}"
        ctype = "application/pdf" if is_pdf else "text/plain; charset=utf-8"
        resp = Response(
            data,
            mimetype=ctype,
            headers={
                "Content-Disposition": "inline",
                "Cache-Control": "private, max-age=3600",
            },
        )
        resp.set_etag(etag_token)
        return resp.make_conditional(request, accept_ranges=True, complete_length=len(data))

    @app.get("/sources/<material_id>/page/<int:page>.png")
    def source_pdf_page(material_id: str, page: int):
        if page < 1:
            abort(404, "页码必须为正整数")
        c = conn()
        meta = db.get_material_file_meta(c, material_id)
        if not meta.get("has_file"):
            abort(404, "该素材未附带原始 PDF 文件")

        sha = str(meta.get("file_sha256") or "").strip()
        if sha:
            etag_token = f"{sha}-p{page}-s2"
            if request.if_none_match.contains(etag_token):
                resp = Response(
                    status=304,
                    headers={"Cache-Control": "private, max-age=3600"},
                )
                resp.set_etag(etag_token)
                return resp
            with _PDF_PAGE_LOCK:
                cached = _PDF_PAGE_CACHE.get((sha, page))
                if cached is not None:
                    _PDF_PAGE_CACHE.move_to_end((sha, page))
            if cached is not None:
                png_bytes, page_count = cached
                resp = Response(
                    png_bytes,
                    mimetype="image/png",
                    headers={
                        "Cache-Control": "private, max-age=3600",
                        "X-PDF-Page-Count": str(page_count),
                    },
                )
                resp.set_etag(etag_token)
                return resp

        mat = db.get_material(c, material_id, include_bytes=True)
        raw = mat.get("file_bytes")
        if not raw:
            abort(404, "该素材未附带原始 PDF 文件")
        data = bytes(raw)
        is_pdf = str(mat.get("file_name", "")).lower().endswith(".pdf") or data[:5] == b"%PDF-"
        if not is_pdf:
            abort(404, "该素材非 PDF 文件")

        png_bytes, page_count = parser.render_pdf_single_page_png(data, page, scale=2.0)
        if not sha:
            sha = parser.sha256_bytes(data)
        etag_token = f"{sha}-p{page}-s2"
        with _PDF_PAGE_LOCK:
            _PDF_PAGE_CACHE[(sha, page)] = (png_bytes, page_count)
            _PDF_PAGE_CACHE.move_to_end((sha, page))
            while len(_PDF_PAGE_CACHE) > _PDF_PAGE_CACHE_MAX:
                _PDF_PAGE_CACHE.popitem(last=False)

        resp = Response(
            png_bytes,
            mimetype="image/png",
            headers={
                "Cache-Control": "private, max-age=3600",
                "X-PDF-Page-Count": str(page_count),
            },
        )
        resp.set_etag(etag_token)
        return resp

    @app.post("/sources/<material_id>/revise")
    def source_revise(material_id: str):
        c = conn()
        mat = db.get_material(c, material_id)
        if mat["status"] not in ("waiting_human", "failed", "confirmed"):
            raise ValueError("当前状态不允许发起 Agent 修订")
        instruction = request.form.get("instruction", "").strip()
        if not instruction:
            raise ValueError("请填写修订意见")
        c.execute(
            """
            UPDATE materials
               SET status = 'running', error_message = '', revision = revision + 1, updated_at = clock_timestamp()
             WHERE material_id = %s
            """,
            (material_id,),
        )
        db.enqueue_run(
            c,
            "material_extract",
            material_id,
            mat["revision"] + 1,
            current_actor(),
            instruction=instruction,
        )
        db.record_hitl_revision(
            c,
            target_kind="material",
            target_id=material_id,
            domain_code=mat["domain_code"],
            action_type="nl_revise",
            instruction=instruction,
            diff_summary={},
            actor=current_actor(),
        )
        return redirect(f"/sources/{material_id}", code=303)

    def _parse_material_edit_form(mat: dict, form) -> tuple[str, dict, dict]:
        edit_mode = form.get("edit_mode", "").strip()
        if edit_mode == "structured":
            if not isinstance(mat.get("three_layer_draft"), dict):
                raise ValueError("缺少三层结构化草稿，无法执行结构化直编")
            edited = copy.deepcopy(mat["three_layer_draft"])
            edited["abstract_zh"] = form.get("abstract_zh", edited.get("abstract_zh", "")).strip()
            if any(
                k in form for k in ("meta_original_title", "meta_doi", "meta_year", "meta_venue")
            ):
                prev_meta = edited.get("source_meta") or {}
                edited["source_meta"] = {
                    "original_title": form.get(
                        "meta_original_title", prev_meta.get("original_title", "")
                    ).strip(),
                    "doi": form.get("meta_doi", prev_meta.get("doi", "")).strip(),
                    "year": form.get("meta_year", prev_meta.get("year", "")).strip(),
                    "venue": form.get("meta_venue", prev_meta.get("venue", "")).strip(),
                }
            ts_re = re.compile(r"^ts_(\d+)_")
            ts_indices = sorted({int(m.group(1)) for k in form.keys() if (m := ts_re.match(k))})
            if ts_indices or "has_ts_editor" in form:
                parsed_ts: list[dict] = []
                existing_ts_list = edited.get("test_systems") or []
                for k_idx in ts_indices:
                    ts_id = form.get(f"ts_{k_idx}_system_id", "").strip()
                    ts_name = form.get(f"ts_{k_idx}_name", "").strip()
                    ts_type = form.get(f"ts_{k_idx}_system_type", "").strip()
                    if not any((ts_id, ts_name, ts_type)):
                        continue
                    prev_ts = (
                        existing_ts_list[k_idx]
                        if k_idx < len(existing_ts_list)
                        and isinstance(existing_ts_list[k_idx], dict)
                        else {}
                    )
                    ts_obj: dict[str, object] = {
                        "system_id": ts_id or prev_ts.get("system_id") or f"ts_{k_idx + 1}",
                        "name": ts_name,
                        "system_type": ts_type or prev_ts.get("system_type") or "other",
                    }
                    for opt_k in (
                        "cathode",
                        "anode",
                        "electrolyte",
                        "test_conditions",
                        "missing_info",
                    ):
                        if f"ts_{k_idx}_{opt_k}" in form:
                            v = form.get(f"ts_{k_idx}_{opt_k}", "").strip()
                            if v:
                                ts_obj[opt_k] = v
                        elif prev_ts.get(opt_k):
                            ts_obj[opt_k] = prev_ts[opt_k]
                    parsed_ts.append(ts_obj)
                if parsed_ts:
                    edited["test_systems"] = parsed_ts
                elif "has_ts_editor" in form and not ts_indices:
                    edited.pop("test_systems", None)
            for i, unit in enumerate(edited.get("study_units", [])):
                unit["question"] = form.get(f"unit_{i}_question", unit.get("question", "")).strip()
                unit["design"] = form.get(f"unit_{i}_design", unit.get("design", "")).strip()
                unit["summary"] = form.get(f"unit_{i}_summary", unit.get("summary", "")).strip()
                unit["limit_text"] = form.get(
                    f"unit_{i}_limit_text", unit.get("limit_text", "")
                ).strip()
                if f"unit_{i}_confounders" in form:
                    cf_val = form.get(f"unit_{i}_confounders", "").strip()
                    if cf_val:
                        unit["confounders"] = cf_val
                    else:
                        unit.pop("confounders", None)
                if f"unit_{i}_missing_params" in form:
                    raw_mp = form.get(f"unit_{i}_missing_params", "").strip()
                    mp_list = [x.strip() for x in re.split(r"[,，、;\n]+", raw_mp) if x.strip()]
                    if mp_list:
                        unit["missing_params"] = mp_list
                    else:
                        unit.pop("missing_params", None)
                for s_idx, sample in enumerate(unit.get("samples", [])):
                    sp = f"unit_{i}_sample_{s_idx}_"
                    if f"{sp}name" in form:
                        sample["name"] = form.get(f"{sp}name", "").strip()
                    if f"{sp}role" in form:
                        sample["role"] = form.get(f"{sp}role", "").strip()
                    if f"{sp}composition" in form:
                        sample["composition"] = form.get(f"{sp}composition", "").strip()
                    if f"{sp}process_route" in form:
                        pr_val = form.get(f"{sp}process_route", "").strip()
                        if pr_val or "process_route" in sample:
                            sample["process_route"] = pr_val
                    if f"{sp}material_family" in form:
                        mf_val = form.get(f"{sp}material_family", "").strip()
                        if mf_val or "material_family" in sample:
                            sample["material_family"] = mf_val
                    if f"{sp}sample_type" in form:
                        st_val = form.get(f"{sp}sample_type", "").strip()
                        if st_val:
                            sample["sample_type"] = st_val
                        else:
                            sample.pop("sample_type", None)
                    if f"{sp}modification_tags" in form:
                        raw_tags = form.get(f"{sp}modification_tags", "").strip()
                        tag_list = [
                            x.strip() for x in re.split(r"[,，、;\n]+", raw_tags) if x.strip()
                        ]
                        if tag_list:
                            sample["modification_tags"] = tag_list
                        else:
                            sample.pop("modification_tags", None)

                    ing_re = re.compile(rf"^{re.escape(sp)}ing_(\d+)_")
                    ing_indices = sorted(
                        {int(m.group(1)) for k in form.keys() if (m := ing_re.match(k))}
                    )
                    if ing_indices or f"{sp}has_ing_editor" in form:
                        prev_ings = sample.get("ingredients") or []
                        parsed_ings: list[dict] = []
                        for k_idx in ing_indices:
                            i_name = form.get(f"{sp}ing_{k_idx}_name", "").strip()
                            i_role = form.get(f"{sp}ing_{k_idx}_role", "").strip()
                            i_grade = form.get(f"{sp}ing_{k_idx}_grade", "").strip()
                            prev_ing = (
                                prev_ings[k_idx]
                                if k_idx < len(prev_ings) and isinstance(prev_ings[k_idx], dict)
                                else {}
                            )
                            if f"{sp}ing_{k_idx}_specs" in form:
                                i_specs = form.get(f"{sp}ing_{k_idx}_specs", "").strip()
                            else:
                                i_specs = str(prev_ing.get("specs") or "").strip()
                            i_amt = form.get(f"{sp}ing_{k_idx}_amount_text", "").strip()
                            i_unit = form.get(f"{sp}ing_{k_idx}_unit", "").strip()
                            i_var = form.get(
                                f"{sp}ing_{k_idx}_is_variable", ""
                            ).strip().lower() in ("1", "true", "on", "yes")
                            raw_props_json = form.get(f"{sp}ing_{k_idx}_properties_json")
                            i_props: list[dict] = []
                            if raw_props_json is not None:
                                stripped_props = raw_props_json.strip()
                                if stripped_props:
                                    try:
                                        parsed_props = json.loads(stripped_props)
                                    except json.JSONDecodeError as exc:
                                        raise ValueError(
                                            f"组分 {i_name or k_idx} 物性参数 JSON 格式错误: {exc}"
                                        ) from None
                                    if not isinstance(parsed_props, list):
                                        raise ValueError(
                                            f"组分 {i_name or k_idx} 物性参数必须为 JSON 数组"
                                        )
                                    for p_item in parsed_props:
                                        if not isinstance(p_item, dict):
                                            continue
                                        p_name = str(p_item.get("prop") or "").strip()
                                        p_val = str(p_item.get("value_text") or "").strip()
                                        p_unit = str(p_item.get("unit") or "").strip()
                                        if not (p_name and p_val):
                                            continue
                                        p_num = p_item.get("value_num")
                                        if p_num is None:
                                            p_num, _ = schemas.parse_numeric_value(p_val)
                                        prop_obj: dict[str, object] = {
                                            "prop": p_name,
                                            "value_text": p_val,
                                            "unit": p_unit,
                                        }
                                        if p_num is not None:
                                            prop_obj["value_num"] = p_num
                                        i_props.append(prop_obj)
                            elif isinstance(prev_ing.get("properties"), list):
                                i_props = list(prev_ing["properties"])
                            if not any((i_name, i_role, i_grade, i_specs, i_amt, i_unit, i_props)):
                                continue
                            ing_obj: dict[str, object] = {
                                "name": i_name,
                                "role": i_role,
                                "grade": i_grade,
                                "amount_text": i_amt,
                                "unit": i_unit,
                                "is_variable": i_var,
                            }
                            if i_specs:
                                ing_obj["specs"] = i_specs
                            if i_props:
                                ing_obj["properties"] = i_props
                            parsed_ings.append(ing_obj)
                        if parsed_ings:
                            sample["ingredients"] = parsed_ings
                        else:
                            sample.pop("ingredients", None)

                    pp_re = re.compile(rf"^{re.escape(sp)}pp_(\d+)_")
                    pp_indices = sorted(
                        {int(m.group(1)) for k in form.keys() if (m := pp_re.match(k))}
                    )
                    if pp_indices or f"{sp}has_pp_editor" in form:
                        parsed_pps: list[dict] = []
                        for k_idx in pp_indices:
                            p_stage = form.get(f"{sp}pp_{k_idx}_stage", "").strip()
                            p_param = form.get(f"{sp}pp_{k_idx}_param", "").strip()
                            p_val = form.get(f"{sp}pp_{k_idx}_value_text", "").strip()
                            p_unit = form.get(f"{sp}pp_{k_idx}_unit", "").strip()
                            if not any((p_stage, p_param, p_val, p_unit)):
                                continue
                            parsed_pps.append(
                                {
                                    "stage": p_stage,
                                    "param": p_param,
                                    "value_text": p_val,
                                    "unit": p_unit,
                                }
                            )
                        if parsed_pps:
                            sample["process_params"] = parsed_pps
                        else:
                            sample.pop("process_params", None)
            for i, meas in enumerate(edited.get("measurements", [])):
                prev_value_text = str(meas.get("value_text") or "").strip()
                meas["metric"] = form.get(f"meas_{i}_metric", meas.get("metric", "")).strip()
                meas["value_text"] = form.get(
                    f"meas_{i}_value_text", meas.get("value_text", "")
                ).strip()
                meas["unit"] = form.get(f"meas_{i}_unit", meas.get("unit", "")).strip()
                meas["baseline_delta"] = form.get(
                    f"meas_{i}_baseline_delta", meas.get("baseline_delta", "")
                ).strip()
                meas["conditions"] = form.get(
                    f"meas_{i}_conditions", meas.get("conditions", "")
                ).strip()
                parsed_num, has_approx = schemas.parse_numeric_value(meas["value_text"])
                if parsed_num is not None:
                    meas["value_num"] = parsed_num
                elif meas["value_text"] != prev_value_text:
                    meas.pop("value_num", None)
                if f"meas_{i}_is_approx" in form or "has_meas_approx_editor" in form:
                    approx_checked = form.get(f"meas_{i}_is_approx", "").strip().lower() in (
                        "1",
                        "true",
                        "on",
                        "yes",
                    )
                    if approx_checked or has_approx:
                        meas["is_approx"] = True
                    else:
                        meas.pop("is_approx", None)
                elif has_approx:
                    meas["is_approx"] = True
                for m_opt_key in ("uncertainty", "replicates"):
                    raw_opt = form.get(f"meas_{i}_{m_opt_key}")
                    if raw_opt is not None:
                        cleaned_opt = raw_opt.strip()
                        if cleaned_opt:
                            meas[m_opt_key] = cleaned_opt
                        else:
                            meas.pop(m_opt_key, None)
                raw_origin = form.get(f"meas_{i}_data_origin")
                if raw_origin is not None:
                    origin_val = raw_origin.strip()
                    if origin_val:
                        meas["data_origin"] = origin_val
                    else:
                        meas.pop("data_origin", None)
                for m_key in (
                    "measurement_object",
                    "measurement_basis",
                    "test_system_id",
                    "metric_direction",
                ):
                    raw_val = form.get(f"meas_{i}_{m_key}")
                    if raw_val is not None:
                        cleaned_val = raw_val.strip()
                        if cleaned_val:
                            meas[m_key] = cleaned_val
                        else:
                            meas.pop(m_key, None)
            for i, obs in enumerate(edited.get("observations") or []):
                if not isinstance(obs, dict):
                    continue
                if f"obs_{i}_method" in form:
                    obs["method"] = form.get(f"obs_{i}_method", "").strip()
                if f"obs_{i}_summary" in form:
                    obs["summary"] = form.get(f"obs_{i}_summary", "").strip()
                for o_key in ("observation_object", "conditions", "test_system_id"):
                    raw_val = form.get(f"obs_{i}_{o_key}")
                    if raw_val is not None:
                        cleaned_val = raw_val.strip()
                        if cleaned_val:
                            obs[o_key] = cleaned_val
                        else:
                            obs.pop(o_key, None)
            for i, finding in enumerate(edited.get("findings", [])):
                finding["relation_to_l1"] = form.get(
                    f"find_{i}_relation_to_l1", finding.get("relation_to_l1", "supports")
                ).strip()
                finding["statement"] = form.get(
                    f"find_{i}_statement", finding.get("statement", "")
                ).strip()
                finding["conditions"] = form.get(
                    f"find_{i}_conditions", finding.get("conditions", "")
                ).strip()
                finding["assessment"] = form.get(
                    f"find_{i}_assessment", finding.get("assessment", "unassessed")
                ).strip()
                finding["assessment_rationale"] = form.get(
                    f"find_{i}_assessment_rationale", finding.get("assessment_rationale", "")
                ).strip()
                raw_eb = form.get(f"find_{i}_evidence_basis")
                if raw_eb is not None:
                    eb_val = raw_eb.strip()
                    if eb_val:
                        finding["evidence_basis"] = eb_val
                    else:
                        finding.pop("evidence_basis", None)
                for f_key in ("claim_type", "applicable_scope", "confounder_note"):
                    raw_val = form.get(f"find_{i}_{f_key}")
                    if raw_val is not None:
                        cleaned_val = raw_val.strip()
                        if cleaned_val:
                            finding[f_key] = cleaned_val
                        else:
                            finding.pop(f_key, None)
                if any(f"find_{i}_eq_{eq_k}" in form for eq_k in schemas.EVIDENCE_QUALITY_KEYS):
                    eq_obj = {
                        eq_k: form.get(f"find_{i}_eq_{eq_k}", "").strip()
                        for eq_k in schemas.EVIDENCE_QUALITY_KEYS
                    }
                    if any(eq_obj.values()):
                        finding["evidence_quality"] = eq_obj
                    else:
                        finding.pop("evidence_quality", None)
                raw_obs_ids = form.get(f"find_{i}_observation_ids")
                if raw_obs_ids is not None:
                    obs_id_list = [
                        x.strip() for x in re.split(r"[,，\s]+", raw_obs_ids) if x.strip()
                    ]
                    if obs_id_list:
                        finding["observation_ids"] = obs_id_list
                    else:
                        finding.pop("observation_ids", None)
            for i, loc in enumerate(edited.get("locators", [])):
                raw_page = form.get(f"loc_{i}_page", str(loc.get("page", 1))).strip()
                try:
                    page_num = int(raw_page)
                except ValueError as exc:
                    raise ValueError("L3 原文定位页码必须为正整数") from exc
                if page_num <= 0:
                    raise ValueError("L3 原文定位页码必须为正整数")
                loc["page"] = page_num
                loc["section"] = form.get(f"loc_{i}_section", loc.get("section", "")).strip()
                loc["quote"] = form.get(f"loc_{i}_quote", loc.get("quote", "")).strip()
        else:
            raw_json = form.get("draft_json", "").strip()
            try:
                edited = json.loads(raw_json)
            except json.JSONDecodeError as exc:
                raise ValueError(f"三层 JSON 格式错误: {exc}") from None
        errors = schemas.validate_three_layer(edited)
        if errors:
            raise ValueError("内容结构完整性校验未通过：" + "；".join(errors[:5]))
        new_title = form.get("title", "").strip() or edited.get("title") or mat["title"]
        edited["title"] = new_title
        audit = dict(
            mat.get("audit_report")
            or {
                "precision_rate": 1.0,
                "recall_rate": 1.0,
                "summary": "人工直接编辑并通过闭合校验",
                "flagged_items": [],
                "missed_candidates": [],
            }
        )
        audit["schema_valid"] = True
        audit["closure_errors"] = []
        return new_title, edited, audit

    @app.post("/sources/<material_id>/edit")
    def source_edit(material_id: str):
        c = conn()
        mat = db.get_material(c, material_id)
        if mat["status"] not in ("waiting_human", "confirmed"):
            raise ValueError("请等待 Agent 完成后再人工编辑")
        new_title, edited, audit = _parse_material_edit_form(mat, request.form)
        before_draft = (
            {**mat["three_layer_draft"], "title": mat.get("title") or ""}
            if isinstance(mat.get("three_layer_draft"), dict)
            else mat.get("three_layer_draft")
        )
        diff_summary = eval_replay.compute_three_layer_hitl_diff(before_draft, edited)
        if new_title != (mat.get("title") or ""):
            diff_summary["title_changed"] = True
            diff_summary["changed"] = True
        c.execute(
            """
            UPDATE materials
               SET title = %s, three_layer_draft = %s, audit_report = %s,
                   status = 'waiting_human', revision = revision + 1, updated_at = clock_timestamp()
             WHERE material_id = %s
            """,
            (new_title, Jsonb(edited), Jsonb(audit), material_id),
        )
        if diff_summary.get("changed"):
            db.record_hitl_revision(
                c,
                target_kind="material",
                target_id=material_id,
                domain_code=mat["domain_code"],
                action_type="inline_edit",
                diff_summary=diff_summary,
                actor=current_actor(),
            )
        return redirect(f"/sources/{material_id}", code=303)

    @app.post("/sources/<material_id>/confirm")
    def source_confirm(material_id: str):
        c = conn()
        mat = db.get_material(c, material_id)
        if mat["status"] not in ("waiting_human", "confirmed"):
            raise ValueError("当前状态不允许确认入库")
        has_inline_edit = (
            request.form.get("edit_mode", "").strip() == "structured"
            or "draft_json" in request.form
        )
        if has_inline_edit:
            new_title, edited, audit = _parse_material_edit_form(mat, request.form)
            before_draft = (
                {**mat["three_layer_draft"], "title": mat.get("title") or ""}
                if isinstance(mat.get("three_layer_draft"), dict)
                else mat.get("three_layer_draft")
            )
            diff_summary = eval_replay.compute_three_layer_hitl_diff(before_draft, edited)
            if new_title != (mat.get("title") or ""):
                diff_summary["title_changed"] = True
                diff_summary["changed"] = True
            c.execute(
                """
                UPDATE materials
                   SET title = %s, three_layer_draft = %s, audit_report = %s,
                       status = 'confirmed', confirmed_by = %s, confirmed_at = clock_timestamp(),
                       revision = revision + 1, updated_at = clock_timestamp()
                 WHERE material_id = %s
                """,
                (new_title, Jsonb(edited), Jsonb(audit), current_actor(), material_id),
            )
            if diff_summary.get("changed"):
                db.record_hitl_revision(
                    c,
                    target_kind="material",
                    target_id=material_id,
                    domain_code=mat["domain_code"],
                    action_type="confirm_with_edit",
                    diff_summary=diff_summary,
                    actor=current_actor(),
                )
        else:
            if not mat.get("three_layer_draft"):
                raise ValueError("缺少三层结构化内容，无法确认入库")
            errors = schemas.validate_three_layer(mat["three_layer_draft"])
            if errors:
                raise ValueError("三层结构校验未通过，请先修订：" + "；".join(errors[:3]))
            c.execute(
                """
                UPDATE materials
                   SET status = 'confirmed', confirmed_by = %s, confirmed_at = clock_timestamp(),
                       revision = revision + 1, updated_at = clock_timestamp()
                 WHERE material_id = %s
                """,
                (current_actor(), material_id),
            )
        return redirect(f"/sources/{material_id}?msg=confirmed", code=303)

    @app.post("/sources/<material_id>/retry")
    def source_retry(material_id: str):
        c = conn()
        mat = db.get_material(c, material_id)
        if mat["status"] == "running":
            raise ValueError("Agent 正在运行中，请勿重复重试")
        if mat["status"] == "deleted":
            raise ValueError("素材已删除，请先恢复后再重试")
        c.execute(
            """
            UPDATE materials
               SET status = 'running', error_message = '', revision = revision + 1, updated_at = clock_timestamp()
             WHERE material_id = %s
            """,
            (material_id,),
        )
        db.enqueue_run(c, "material_extract", material_id, mat["revision"] + 1, current_actor())
        return redirect(f"/sources/{material_id}", code=303)

    @app.post("/sources/<material_id>/delete")
    def source_delete(material_id: str):
        db.soft_delete_material(conn(), material_id, actor=current_actor())
        return redirect(f"/sources?msg=deleted&deleted_id={material_id}", code=303)

    @app.post("/sources/<material_id>/restore")
    def source_restore(material_id: str):
        db.restore_material(conn(), material_id, actor=current_actor())
        return redirect(f"/sources/{material_id}", code=303)

    @app.get("/library")
    def library():
        c = conn()
        view = request.args.get("view", "measurements").strip()
        if view not in ("measurements", "findings", "observations"):
            view = "measurements"
        domain_filter = request.args.get("domain", "").strip()
        type_filter = request.args.get("type", "").strip()
        metric_filter = request.args.get("metric", "").strip()
        route_filter = request.args.get("route", "").strip()
        assessment_filter = request.args.get("assessment", "").strip()
        evidence_basis_filter = request.args.get("evidence_basis", "").strip()
        data_origin_filter = request.args.get("data_origin", "").strip()
        measurement_object_filter = request.args.get("measurement_object", "").strip()
        claim_type_filter = request.args.get("claim_type", "").strip()
        observation_object_filter = request.args.get("observation_object", "").strip()
        q = request.args.get("q", "").strip()
        page, per_page = _parse_page_args(50)
        proj = db.project_library_views(
            c,
            domain_code=domain_filter,
            material_type=type_filter,
            metric=metric_filter,
            process_route=route_filter,
            assessment=assessment_filter,
            evidence_basis=evidence_basis_filter,
            data_origin=data_origin_filter,
            measurement_object=measurement_object_filter,
            claim_type=claim_type_filter,
            observation_object=observation_object_filter,
            query=q,
            view=view,
            page=page,
            per_page=per_page,
        )
        proj["measurements"] = [dict(r) for r in proj["measurements"]]
        proj["findings"] = [dict(r) for r in proj["findings"]]
        proj["observations"] = [dict(r) for r in proj.get("observations", [])]
        mat_ids = sorted(
            {r["material_id"] for r in proj["measurements"]}
            | {r["material_id"] for r in proj["findings"]}
        )
        if mat_ids:
            draft_rows = c.execute(
                "SELECT material_id, three_layer_draft FROM materials WHERE material_id = ANY(%s)",
                (mat_ids,),
            ).fetchall()
            meas_meta: dict[tuple[str, str], dict] = {}
            find_meta: dict[tuple[str, str], dict] = {}
            for dr in draft_rows:
                d = dr.get("three_layer_draft") or {}
                mid_mat = dr["material_id"]
                for m in d.get("measurements") or []:
                    if isinstance(m, dict) and m.get("measurement_id"):
                        meas_meta[(mid_mat, str(m["measurement_id"]))] = m
                for f in d.get("findings") or []:
                    if isinstance(f, dict) and f.get("finding_id"):
                        find_meta[(mid_mat, str(f["finding_id"]))] = f
            for row in proj["measurements"]:
                m = meas_meta.get((row["material_id"], str(row.get("measurement_id") or "")), {})
                if not row.get("measurement_object") and m.get("measurement_object"):
                    row["measurement_object"] = m["measurement_object"]
                if not row.get("measurement_basis") and m.get("measurement_basis"):
                    row["measurement_basis"] = m["measurement_basis"]
                if not row.get("metric_direction"):
                    row["metric_direction"] = m.get(
                        "metric_direction"
                    ) or schemas.infer_metric_direction(str(row.get("metric") or ""))
                if m.get("is_approx") is not None:
                    row["is_approx"] = bool(m.get("is_approx"))
                if m.get("uncertainty"):
                    row["uncertainty"] = m["uncertainty"]
                if m.get("replicates"):
                    row["replicates"] = m["replicates"]
            for row in proj["findings"]:
                f = find_meta.get((row["material_id"], str(row.get("finding_id") or "")), {})
                if not row.get("claim_type") and f.get("claim_type"):
                    row["claim_type"] = f["claim_type"]
        if view == "findings":
            filtered_total = proj["filtered_findings"]
        elif view == "observations":
            filtered_total = proj["filtered_observations"]
        else:
            filtered_total = proj["filtered_measurements"]
        pagination = _build_pagination(
            filtered_total,
            proj["page"],
            proj["per_page"],
            "/library",
            {
                "view": view,
                "domain": domain_filter,
                "type": type_filter,
                "metric": metric_filter if view == "measurements" else "",
                "route": route_filter if view == "measurements" else "",
                "data_origin": data_origin_filter if view == "measurements" else "",
                "measurement_object": (measurement_object_filter if view == "measurements" else ""),
                "assessment": assessment_filter if view == "findings" else "",
                "evidence_basis": evidence_basis_filter if view == "findings" else "",
                "claim_type": claim_type_filter if view == "findings" else "",
                "observation_object": (observation_object_filter if view == "observations" else ""),
                "q": q,
            },
            per_page_choices=(50, 100),
        )
        return render_page(
            "library.html",
            area="library",
            title="科学库",
            view=view,
            domains=db.list_domains(c),
            proj=proj,
            pagination=pagination,
            domain_filter=domain_filter,
            type_filter=type_filter,
            metric_filter=metric_filter,
            route_filter=route_filter,
            assessment_filter=assessment_filter,
            evidence_basis_filter=evidence_basis_filter,
            data_origin_filter=data_origin_filter,
            measurement_object_filter=measurement_object_filter,
            claim_type_filter=claim_type_filter,
            observation_object_filter=observation_object_filter,
            q=q,
        )

    @app.get("/library/export")
    def library_export():
        c = conn()
        fmt = request.args.get("format", "csv").strip().lower()
        if fmt not in ("csv", "xlsx"):
            raise ValueError("仅支持 csv 或 xlsx 导出格式")
        mode = request.args.get("mode", "readable").strip().lower() or "readable"
        if mode not in ("readable", "ml"):
            raise ValueError("仅支持 readable 或 ml 导出模式")
        domain_filter = request.args.get("domain", "").strip()
        type_filter = request.args.get("type", "").strip()
        metric_filter = request.args.get("metric", "").strip()
        route_filter = request.args.get("route", "").strip()
        q = request.args.get("q", "").strip()
        headers, rows = export.build_library_wide_table(
            c,
            domain_code=domain_filter,
            material_type=type_filter,
            metric=metric_filter,
            process_route=route_filter,
            query=q,
            mode=mode,
        )
        safe_domain = re.sub(r"[^A-Za-z0-9_-]+", "", domain_filter)[:40]
        suffix = f"-{safe_domain}" if safe_domain else ""
        mode_suffix = "-ml" if mode == "ml" else ""
        if fmt == "xlsx":
            payload = export.render_xlsx_bytes(headers, rows)
            mime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            fname = f"material-brain-library{suffix}{mode_suffix}.xlsx"
        else:
            payload = export.render_csv_bytes(headers, rows)
            mime = "text/csv; charset=utf-8"
            fname = f"material-brain-library{suffix}{mode_suffix}.csv"
        return Response(
            payload,
            mimetype=mime,
            headers={"Content-Disposition": f'attachment; filename="{fname}"'},
        )

    @app.route("/tasks", methods=["GET", "POST"])
    def tasks():
        c = conn()
        if request.method == "POST":
            domain_code = request.form.get("domain_code", "").strip()
            db.get_domain(c, domain_code)
            goal_input = request.form.get("goal_input", "").strip()
            if not goal_input:
                raise ValueError("研究问题或产品目标必填")
            ref_domains = [
                code.strip() for code in request.form.getlist("reference_domains") if code.strip()
            ]
            task = db.create_rd_task(
                c,
                domain_code=domain_code,
                goal_input=goal_input,
                created_by=current_actor(),
                reference_domains=ref_domains,
            )
            db.enqueue_run(c, "rd_plan", task["task_id"], task["revision"], current_actor())
            return redirect(f"/tasks/{task['task_id']}", code=303)

        domain_filter = request.args.get("domain", "").strip()
        preset_ref_domains: list[str] = []
        for raw_rc in request.args.getlist("preset_ref_domains"):
            for part in raw_rc.split(","):
                cleaned = part.strip()
                if cleaned and cleaned not in preset_ref_domains:
                    preset_ref_domains.append(cleaned)
        return render_page(
            "tasks.html",
            area="tasks",
            title="研发空间",
            domains=db.list_domains(c),
            tasks=db.list_rd_tasks(c, domain_code=domain_filter),
            domain_filter=domain_filter,
            preset_domain=request.args.get("preset_domain", "").strip(),
            preset_ref_domains=preset_ref_domains,
            preset_goal=request.args.get("preset_goal", "").strip(),
        )

    @app.get("/tasks/<task_id>")
    def task_detail(task_id: str):
        c = conn()
        task = db.get_rd_task(c, task_id)
        plan_run = db.latest_run(c, "rd_plan", task_id)
        fb_run = db.latest_run(c, "rd_feedback", task_id)
        run = (
            fb_run
            if (fb_run and fb_run["state"] in ("queued", "running"))
            else (plan_run or fb_run)
        )
        if fb_run and task["plan_status"] == "locked" and task.get("produced_material_id"):
            run = fb_run
        cited_titles: dict[str, str] = {}
        citations = (task.get("plan_draft") or {}).get("evidence_citations") or []
        cited_ids = [cite["material_id"] for cite in citations if cite.get("material_id")]
        if cited_ids:
            rows = c.execute(
                "SELECT material_id, title FROM materials WHERE material_id = ANY(%s)",
                (cited_ids,),
            ).fetchall()
            cited_titles = {r["material_id"]: r["title"] for r in rows}
        return render_page(
            "task_detail.html",
            area="tasks",
            title=f"{task['task_id']} · {task['title']}",
            task=task,
            run=run,
            cited_titles=cited_titles,
            msg=request.args.get("msg", "").strip(),
        )

    @app.post("/tasks/<task_id>/title")
    def task_title(task_id: str):
        db.update_rd_task_title(conn(), task_id, request.form.get("title", ""))
        return redirect(f"/tasks/{task_id}", code=303)

    @app.post("/tasks/<task_id>/revise")
    def task_revise(task_id: str):
        c = conn()
        task = db.get_rd_task(c, task_id)
        if task["plan_status"] not in ("waiting_human", "failed"):
            raise ValueError("方案已锁定或正在运行中，不允许发起方案修订")
        instruction = request.form.get("instruction", "").strip()
        if not instruction:
            raise ValueError("请填写方案修订意见")
        c.execute(
            """
            UPDATE rd_tasks
               SET plan_status = 'running', error_message = '', revision = revision + 1, updated_at = clock_timestamp()
             WHERE task_id = %s
            """,
            (task_id,),
        )
        db.enqueue_run(
            c, "rd_plan", task_id, task["revision"] + 1, current_actor(), instruction=instruction
        )
        return redirect(f"/tasks/{task_id}", code=303)

    def _parse_plan_edit_form(task: dict, form) -> tuple[str, dict]:
        edit_mode = form.get("edit_mode", "").strip()
        if edit_mode == "structured":
            if not isinstance(task.get("plan_draft"), dict):
                raise ValueError("缺少实验方案草稿，无法执行结构化直编")
            edited = copy.deepcopy(task["plan_draft"])
            edited["hypothesis"] = form.get("hypothesis", edited.get("hypothesis", "")).strip()
            edited["test_protocol"] = form.get(
                "test_protocol", edited.get("test_protocol", "")
            ).strip()
            edited["risk_boundaries"] = form.get(
                "risk_boundaries", edited.get("risk_boundaries", "")
            ).strip()
            for i, row in enumerate(edited.get("experimental_matrix", [])):
                row["sample_name"] = form.get(
                    f"matrix_{i}_sample_name", row.get("sample_name", "")
                ).strip()
                row["role"] = form.get(f"matrix_{i}_role", row.get("role", "")).strip()
                row["formulation_or_process"] = form.get(
                    f"matrix_{i}_formulation_or_process", row.get("formulation_or_process", "")
                ).strip()
                row["expected_effect"] = form.get(
                    f"matrix_{i}_expected_effect", row.get("expected_effect", "")
                ).strip()
            for i, crit in enumerate(edited.get("success_criteria", [])):
                crit["metric"] = form.get(f"crit_{i}_metric", crit.get("metric", "")).strip()
                crit["target"] = form.get(f"crit_{i}_target", crit.get("target", "")).strip()
                crit["unit"] = form.get(f"crit_{i}_unit", crit.get("unit", "")).strip()
                crit["method"] = form.get(f"crit_{i}_method", crit.get("method", "")).strip()
        else:
            raw_json = form.get("plan_json", "").strip()
            try:
                edited = json.loads(raw_json)
            except json.JSONDecodeError as exc:
                raise ValueError(f"方案 JSON 格式错误: {exc}") from None
        errors = schemas.validate_rd_plan(edited)
        if errors:
            raise ValueError("方案结构校验失败：" + "；".join(errors[:3]))
        new_title = edited["generated_title"].strip() or task["title"]
        return new_title, edited

    @app.post("/tasks/<task_id>/edit")
    def task_edit(task_id: str):
        c = conn()
        task = db.get_rd_task(c, task_id)
        if task["plan_status"] not in ("waiting_human", "failed"):
            raise ValueError("仅待人工核对或待修订状态允许直接编辑实验方案")
        new_title, edited = _parse_plan_edit_form(task, request.form)
        c.execute(
            """
            UPDATE rd_tasks
               SET title = CASE WHEN title_customized THEN title ELSE %s END,
                   plan_draft = %s, plan_status = 'waiting_human',
                   revision = revision + 1, updated_at = clock_timestamp()
             WHERE task_id = %s
            """,
            (new_title, Jsonb(edited), task_id),
        )
        return redirect(f"/tasks/{task_id}", code=303)

    @app.post("/tasks/<task_id>/lock")
    def task_lock(task_id: str):
        c = conn()
        task = db.get_rd_task(c, task_id)
        if task["plan_status"] not in ("waiting_human", "failed"):
            raise ValueError("仅待人工核对或待修订状态允许确认并锁定方案")
        has_inline_edit = (
            request.form.get("edit_mode", "").strip() == "structured" or "plan_json" in request.form
        )
        if has_inline_edit:
            new_title, edited = _parse_plan_edit_form(task, request.form)
            c.execute(
                """
                UPDATE rd_tasks
                   SET title = CASE WHEN title_customized THEN title ELSE %s END,
                       plan_draft = %s, plan_status = 'locked', error_message = '',
                       revision = revision + 1, updated_at = clock_timestamp()
                 WHERE task_id = %s
                """,
                (new_title, Jsonb(edited), task_id),
            )
        else:
            if not task.get("plan_draft"):
                raise ValueError("缺少实验方案，无法锁定")
            errors = schemas.validate_rd_plan(task["plan_draft"])
            if errors:
                raise ValueError("方案结构校验失败：" + "；".join(errors[:3]))
            c.execute(
                """
                UPDATE rd_tasks
                   SET plan_status = 'locked', error_message = '',
                       revision = revision + 1, updated_at = clock_timestamp()
                 WHERE task_id = %s
                """,
                (task_id,),
            )
        return redirect(f"/tasks/{task_id}?msg=locked", code=303)

    @app.post("/tasks/<task_id>/feedback")
    def task_feedback(task_id: str):
        c = conn()
        task = db.get_rd_task(c, task_id)
        if task["plan_status"] != "locked":
            raise ValueError("请先确认并锁定实验方案，再录入实验结果")
        active_fb = db.latest_run(c, "rd_feedback", task_id)
        if active_fb and active_fb["state"] in ("queued", "running"):
            raise ValueError("实验结果正在分析中，请勿重复提交")
        notes = request.form.get("notes", "").strip()
        upload = request.files.get("attachment")
        attachment_md = ""
        attachment_name = ""
        if upload and upload.filename:
            attachment_name = Path(upload.filename).name
            raw = upload.read()
            if raw:
                _, attachment_md = parser.parse_source_bytes(attachment_name, raw)
        if not notes and not attachment_md:
            raise ValueError("请填写实测数据记录或上传实验附件")
        fb_payload = {
            "notes": notes,
            "attachment_name": attachment_name,
            "attachment_markdown": attachment_md,
        }
        c.execute(
            """
            UPDATE rd_tasks
               SET feedback_input = %s, error_message = '', revision = revision + 1, updated_at = clock_timestamp()
             WHERE task_id = %s
            """,
            (Jsonb(fb_payload), task_id),
        )
        db.enqueue_run(c, "rd_feedback", task_id, task["revision"] + 1, current_actor())
        return redirect(f"/tasks/{task_id}", code=303)

    @app.post("/tasks/<task_id>/retry")
    def task_retry(task_id: str):
        c = conn()
        task = db.get_rd_task(c, task_id)
        if task["plan_status"] not in ("failed", "waiting_human"):
            raise ValueError("方案已锁定或正在运行中，不允许重试方案设计")
        c.execute(
            """
            UPDATE rd_tasks
               SET plan_status = 'running', error_message = '', revision = revision + 1, updated_at = clock_timestamp()
             WHERE task_id = %s
            """,
            (task_id,),
        )
        db.enqueue_run(c, "rd_plan", task_id, task["revision"] + 1, current_actor())
        return redirect(f"/tasks/{task_id}", code=303)

    @app.route("/settings", methods=["GET", "POST"])
    def settings():
        c = conn()
        if request.method == "POST":
            db.save_model_settings(
                c,
                provider_base_url=request.form.get("provider_base_url", ""),
                api_key=request.form.get("api_key", ""),
                model=request.form.get("model", ""),
                proxy_url=request.form.get("proxy_url", ""),
                timeout_seconds=int(request.form.get("timeout_seconds", "600")),
                max_budget_usd=float(request.form.get("max_budget_usd", "2.0")),
                worker_concurrency=int(request.form.get("worker_concurrency", "3")),
                max_attempts=int(request.form.get("max_attempts", "3")),
                auto_refine_rounds=int(request.form.get("auto_refine_rounds", "2")),
                extract_mode=request.form.get("extract_mode"),
                expected_version=int(request.form.get("version", "1")),
                actor=current_actor(),
            )
            return redirect("/settings?tab=runtime&saved=1", code=303)

        tab = request.args.get("tab", "agents").strip()
        if tab not in ("agents", "runtime", "domains", "costs"):
            tab = "agents"
        selected_agent = request.args.get("agent", "material_extract").strip()
        if selected_agent not in agent.DEFAULT_AGENT_PROFILES:
            selected_agent = "material_extract"

        cfg = db.load_model_settings(c, include_secret=False)
        profiles = cfg["agent_profiles"]
        domains = db.list_domains(c)
        customized_count = sum(1 for p in profiles.values() if p["is_customized"])
        cost_summary = db.summarize_cost_totals(c)

        cost_kind = request.args.get("kind", "").strip()
        cost_state = request.args.get("state", "").strip()
        cost_q = request.args.get("q", "").strip()
        try:
            cost_days = int(request.args.get("days", "0") or "0")
        except ValueError:
            cost_days = 0
        cost_page, cost_per_page = _parse_page_args(50)
        ledger = (
            db.list_cost_ledger(
                c,
                target_kind=cost_kind,
                state=cost_state,
                days=cost_days,
                query=cost_q,
                page=cost_page,
                per_page=cost_per_page,
            )
            if tab == "costs"
            else None
        )
        cost_pagination = (
            _build_pagination(
                ledger["total_items"],
                ledger["page"],
                ledger["per_page"],
                "/settings",
                {
                    "tab": "costs",
                    "kind": cost_kind,
                    "state": cost_state,
                    "days": cost_days if cost_days else "",
                    "q": cost_q,
                },
                per_page_choices=(50, 100),
            )
            if ledger is not None
            else None
        )

        saved_msg = ""
        if request.args.get("saved") == "1":
            masked = cfg["api_key_masked"] or "未配置"
            saved_msg = f"模型服务已保存（主节点密钥：{masked}）"
        elif request.args.get("runtime_saved") == "1":
            saved_msg = "运行与容错策略已保存并立即生效"
        elif request.args.get("endpoint_saved") == "1":
            saved_msg = "模型服务节点已保存，故障切换顺序已更新"
        elif request.args.get("endpoint_deleted") == "1":
            saved_msg = "已移除该备用模型服务节点"
        elif request.args.get("agent_saved") == "1":
            saved_msg = f"「{profiles[selected_agent]['name']}」已保存，新任务将立即使用新指令"
        elif request.args.get("agent_reset") == "1":
            saved_msg = f"「{profiles[selected_agent]['name']}」已恢复默认"
        elif request.args.get("domain_saved") == "1":
            saved_msg = "材料领域已更新"

        return render_page(
            "settings.html",
            area="settings",
            title="系统配置",
            tab=tab,
            cfg=cfg,
            profiles=profiles,
            selected_agent=selected_agent,
            active_profile=profiles[selected_agent],
            allowed_tools=agent.ALLOWED_SANDBOX_TOOLS,
            allowed_protocols=agent.ALLOWED_PROTOCOLS,
            protocol_labels=agent.PROTOCOL_LABELS,
            allowed_extract_modes=agent.ALLOWED_EXTRACT_MODES,
            extract_mode_labels=agent.EXTRACT_MODE_LABELS,
            customized_count=customized_count,
            domains=domains,
            cost_summary=cost_summary,
            ledger=ledger,
            cost_pagination=cost_pagination,
            cost_kind=cost_kind,
            cost_state=cost_state,
            cost_days=cost_days,
            cost_q=cost_q,
            saved_msg=saved_msg,
        )

    @app.get("/settings/costs/export")
    def settings_costs_export():
        c = conn()
        cost_kind = request.args.get("kind", "").strip()
        cost_state = request.args.get("state", "").strip()
        cost_q = request.args.get("q", "").strip()
        try:
            cost_days = int(request.args.get("days", "0") or "0")
        except ValueError:
            cost_days = 0
        ledger = db.list_cost_ledger(
            c,
            target_kind=cost_kind,
            state=cost_state,
            days=cost_days,
            query=cost_q,
        )
        headers = [
            "任务ID",
            "业务类型",
            "状态",
            "关联对象ID",
            "对象标题",
            "文件名称",
            "材料领域",
            "调用次数",
            "模型",
            "服务节点",
            "输入Token",
            "输出Token",
            "缓存读取Token",
            "耗时(s)",
            "费用(USD)",
            "操作人",
            "完成时间",
        ]
        rows = [
            [
                item["run_id"],
                item["target_kind_label"],
                item["state"],
                item["target_id"],
                item["target_title"],
                item["file_name"],
                item["domain_name"],
                str(item["call_count"]),
                " / ".join(item["models"]),
                " / ".join(item["endpoints"]),
                str(item["input_tokens"]),
                str(item["output_tokens"]),
                str(item["cache_read_tokens"]),
                f"{item['duration_ms'] / 1000.0:.2f}",
                f"{item['cost_usd']:.6f}",
                item["created_by"],
                item["completed_at"].isoformat() if item.get("completed_at") else "",
            ]
            for item in ledger["items"]
        ]
        payload = export.render_csv_bytes(headers, rows)
        return Response(
            payload,
            mimetype="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": 'attachment; filename="material-brain-cost-ledger.csv"'
            },
        )

    @app.post("/settings/runtime")
    def settings_runtime_save():
        db.save_runtime_globals(
            conn(),
            timeout_seconds=int(request.form.get("timeout_seconds", "600")),
            max_budget_usd=float(request.form.get("max_budget_usd", "2.0")),
            worker_concurrency=int(request.form.get("worker_concurrency", "3")),
            max_attempts=int(request.form.get("max_attempts", "3")),
            auto_refine_rounds=int(request.form.get("auto_refine_rounds", "2")),
            extract_mode=request.form.get("extract_mode"),
            expected_version=int(request.form.get("version", "1")),
            actor=current_actor(),
        )
        return redirect("/settings?tab=runtime&runtime_saved=1", code=303)

    @app.post("/settings/endpoints")
    def settings_endpoint_upsert():
        db.upsert_model_endpoint(
            conn(),
            endpoint_id=request.form.get("endpoint_id", ""),
            name=request.form.get("name", ""),
            provider_base_url=request.form.get("provider_base_url", ""),
            api_key=request.form.get("api_key", ""),
            model=request.form.get("model", ""),
            protocol=request.form.get("protocol", agent.DEFAULT_PROTOCOL),
            proxy_url=request.form.get("proxy_url", ""),
            enabled=request.form.get("enabled", "1") == "1",
            actor=current_actor(),
        )
        return redirect("/settings?tab=runtime&endpoint_saved=1", code=303)

    @app.post("/settings/endpoints/<endpoint_id>/move")
    def settings_endpoint_move(endpoint_id: str):
        direction = request.form.get("direction", "up").strip()
        db.move_model_endpoint(conn(), endpoint_id, direction)
        return redirect("/settings?tab=runtime&endpoint_saved=1", code=303)

    @app.post("/settings/endpoints/<endpoint_id>/toggle")
    def settings_endpoint_toggle(endpoint_id: str):
        db.toggle_model_endpoint(conn(), endpoint_id, actor=current_actor())
        return redirect("/settings?tab=runtime&endpoint_saved=1", code=303)

    @app.post("/settings/endpoints/<endpoint_id>/delete")
    def settings_endpoint_delete(endpoint_id: str):
        db.delete_model_endpoint(conn(), endpoint_id)
        return redirect("/settings?tab=runtime&endpoint_deleted=1", code=303)

    @app.post("/settings/agents/<agent_key>")
    def settings_agent_save(agent_key: str):
        c = conn()
        raw_timeout = request.form.get("timeout_override", "").strip()
        raw_budget = request.form.get("max_budget_override", "").strip()
        db.save_agent_profile(
            c,
            agent_key,
            system_prompt=request.form.get("system_prompt", ""),
            prompt_template=request.form.get("prompt_template", ""),
            allowed_tools=request.form.getlist("allowed_tools"),
            effort=request.form.get("effort", ""),
            model_override=request.form.get("model_override", ""),
            timeout_override=int(raw_timeout) if raw_timeout else None,
            max_budget_override=float(raw_budget) if raw_budget else None,
            actor=current_actor(),
        )
        return redirect(f"/settings?tab=agents&agent={agent_key}&agent_saved=1", code=303)

    @app.post("/settings/agents/<agent_key>/reset")
    def settings_agent_reset(agent_key: str):
        db.reset_agent_profile(conn(), agent_key, actor=current_actor())
        return redirect(f"/settings?tab=agents&agent={agent_key}&agent_reset=1", code=303)

    @app.post("/settings/domains")
    def settings_domains():
        c = conn()
        mode = request.form.get("mode", "create").strip()
        allow_overlap = request.form.get("allow_overlap", "").strip() == "1"
        if mode == "update":
            db.update_domain(
                c,
                request.form.get("domain_code", ""),
                request.form.get("name", ""),
                request.form.get("description", ""),
                request.form.get("focus_hints", ""),
                request.form.get("standard_metrics", ""),
                request.form.get("formulation_slots", ""),
                request.form.get("domain_group", ""),
                request.form.get("authority_ref", ""),
                request.form.get("domain_rules", ""),
                allow_overlap=allow_overlap,
            )
        else:
            db.create_domain(
                c,
                request.form.get("domain_code", ""),
                request.form.get("name", ""),
                request.form.get("description", ""),
                request.form.get("focus_hints", ""),
                request.form.get("standard_metrics", ""),
                request.form.get("formulation_slots", ""),
                request.form.get("domain_group", ""),
                request.form.get("authority_ref", ""),
                request.form.get("domain_rules", ""),
                allow_overlap=allow_overlap,
            )
        return redirect("/settings?tab=domains&domain_saved=1", code=303)

    return app
