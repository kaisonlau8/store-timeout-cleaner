"""超时评分页面。路由都挂在现有 Flask 应用上，沿用同一套登录。"""

from __future__ import annotations

import os
from urllib.parse import quote

from flask import Flask, Response, abort, jsonify, render_template, request

from coverage_query import store_page_href, theater_href
import groups_client
from list_filters import row_visible
import rbac
from score_export import stores_to_csv, stores_to_xlsx
from score_llm import llm_configured, maybe_autostart_review, review_status, start_review_job
from score_query import build_report, parse_range, store_detail
from score_rules import display_reason
from date_ranges import install_date_ranges
from ds.linebreak import nobreak_tail


def _db_path(root: str) -> str:
    return os.environ.get("CLEANER_DB_PATH") or os.path.join(root, "timeout.db")


def _view_report(
    report: dict,
    theater: str | None,
    query: str | None,
    segment: str | None = None,
    allowed_stores: set[str] | None = None,
) -> dict:
    """只筛列表，不重算分档。售后区域选项来自评分行上的 theater（chat_store 多数票）。"""
    theater = (theater or "").strip()
    query = (query or "").strip()
    segment = (segment or "").strip()
    stores = list(report.get("stores") or [])
    if allowed_stores is not None:
        stores = [row for row in stores if (row.get("name") or "") in allowed_stores]
    code_by_name = groups_client.canonical_store_codes_by_name()
    for row in stores:
        if not row.get("code") and row.get("name"):
            resolved_code = code_by_name.get(str(row["name"]).strip()) or groups_client.resolve_store_code(row["name"])
            if resolved_code:
                row["code"] = resolved_code
    theaters = sorted({(row.get("theater") or "").strip() for row in stores if (row.get("theater") or "").strip()})
    if theater and theater not in theaters and allowed_stores is None:
        theaters = sorted(set(theaters) | {theater})
    if allowed_stores is not None:
        segments = []
        segment = ""
        segment_name = ""
        segment_stores = None
    else:
        all_segments = groups_client.list_segments()
        segments = [s for s in all_segments if s.get("slug") != "all-active"]
        segment_name = next((str(s.get("name") or "") for s in all_segments if s.get("slug") == segment), "")
        segment_stores = groups_client.segment_store_names(segment) if segment else None
    shown = [
        row
        for row in stores
        if row_visible(
            {"name": row.get("name") or "", "code": row.get("code") or "", "theater": row.get("theater") or ""},
            theater,
            query,
        )
        and (segment_stores is None or (row.get("name") or "") in segment_stores)
    ]
    view = dict(report)
    view["stores"] = shown
    view["theaters"] = theaters
    view["theater"] = theater
    view["segment"] = segment
    view["segment_name"] = segment_name
    view["segments"] = segments
    view["q"] = query
    view["filtered"] = bool(theater or query or segment)
    view["matched"] = len(shown)
    if allowed_stores is not None:
        view["unmatched"] = 0
    return view


def _kick_review(root: str, start, end, meta: dict) -> dict:
    return maybe_autostart_review(
        root,
        start,
        end,
        pending=meta.get("llm_pending"),
        cached=meta.get("llm_cached"),
        source="page",
    )


def _with_auto_review(root: str, start, end, build):
    payload = build()
    gap = payload.get("llm_available") and payload.get("llm_cached", 0) < payload.get("llm_pending", 0)
    status = _kick_review(root, start, end, payload)
    if gap and status.get("status") in {"done", "error"}:
        payload = build()
    payload["llm_job"] = status
    return payload


def register_score(app: Flask, root: str) -> None:
    install_date_ranges(app)
    app.jinja_env.filters.setdefault("nobreak_tail", nobreak_tail)
    app.jinja_env.filters.setdefault("display_reason", display_reason)
    app.jinja_env.globals.setdefault("theater_href", theater_href)
    app.jinja_env.globals.setdefault("store_href", store_page_href)

    @app.context_processor
    def _inject_score_rbac():
        return {
            "can_view_details": rbac.can_view_details(),
            "can_export": rbac.can_view_exports(),
            "can_view_config": rbac.can_view_config(),
        }

    @app.route("/score")
    def score_page():
        start, end = parse_range(request.args.get("start"), request.args.get("end"))
        db_path = _db_path(root)
        scope = rbac.resolve_store_scope(db_path=db_path)
        if scope is not None and scope["empty"]:
            empty_report = {
                "start": start.isoformat(),
                "end": end.isoformat(),
                "m": 20,
                "mu": 0.0,
                "mu_per_100": 0.0,
                "ranked": 0,
                "unmatched": 0,
                "missing_message": 0,
                "stores": [],
                "theaters": [],
                "theater": "",
                "segment": "",
                "segment_name": "",
                "segments": [],
                "q": "",
                "filtered": False,
                "matched": 0,
                "llm_on": False,
                "llm_available": False,
                "llm_cached": 0,
                "llm_pending": 0,
                "llm_job": {"status": "idle", "updated_at": ""},
            }
            return render_template("score.html", report=empty_report, store_unbound=True)
        allowed = scope["names"] if scope is not None else None
        report = _with_auto_review(
            root, start, end, lambda: build_report(root, start, end, db_path=db_path)
        )
        report = _view_report(
            report,
            request.args.get("theater") or request.args.get("region"),
            request.args.get("q"),
            request.args.get("segment"),
            allowed_stores=allowed,
        )
        return render_template("score.html", report=report, store_unbound=False)

    @app.route("/score/store")
    def score_store_page():
        if not rbac.can_view_details():
            abort(403)
        start, end = parse_range(request.args.get("start"), request.args.get("end"))
        name = (request.args.get("name") or "").strip()
        db_path = _db_path(root)
        scope = rbac.resolve_store_scope(db_path=db_path)
        if scope is not None:
            if scope["empty"] or not name or not rbac.store_scope_allows_store(scope, store_name=name):
                abort(403)
        detail = (
            _with_auto_review(
                root,
                start,
                end,
                lambda: store_detail(root, name, start, end, db_path=db_path),
            )
            if name
            else None
        )
        return render_template(
            "score_detail.html",
            detail=detail,
            start=start.isoformat(),
            end=end.isoformat(),
        )

    @app.route("/api/score/export.csv")
    def score_export_csv():
        if not rbac.can_view_exports():
            return jsonify({"error": "当前账号无权导出评分明细"}), 403
        start, end = parse_range(request.args.get("start"), request.args.get("end"))
        db_path = _db_path(root)
        scope = rbac.resolve_store_scope(db_path=db_path)
        if scope is not None and scope["empty"]:
            return jsonify({"error": "当前门店账号尚未绑定门店，无法导出"}), 403
        allowed = scope["names"] if scope is not None else None
        report = _view_report(
            build_report(root, start, end, db_path=db_path),
            request.args.get("theater") or request.args.get("region"),
            request.args.get("q"),
            request.args.get("segment"),
            allowed_stores=allowed,
        )
        filename = f"门店超时评分_{report['start']}_{report['end']}.csv"
        return Response(
            stores_to_csv(report["stores"]),
            mimetype="text/csv; charset=utf-8-sig",
            headers={"Content-Disposition": "attachment; filename*=UTF-8''" + quote(filename)},
        )

    @app.route("/api/score/export.xlsx")
    def score_export_xlsx():
        if not rbac.can_view_exports():
            return jsonify({"error": "当前账号无权导出评分明细"}), 403
        start, end = parse_range(request.args.get("start"), request.args.get("end"))
        db_path = _db_path(root)
        scope = rbac.resolve_store_scope(db_path=db_path)
        if scope is not None and scope["empty"]:
            return jsonify({"error": "当前门店账号尚未绑定门店，无法导出"}), 403
        allowed = scope["names"] if scope is not None else None
        report = _view_report(
            build_report(root, start, end, db_path=db_path),
            request.args.get("theater") or request.args.get("region"),
            request.args.get("q"),
            request.args.get("segment"),
            allowed_stores=allowed,
        )
        filename = f"门店超时评分_{report['start']}_{report['end']}.xlsx"
        return Response(
            stores_to_xlsx(report["stores"]),
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": "attachment; filename*=UTF-8''" + quote(filename)},
        )

    @app.post("/api/score/llm-review")
    def score_llm_review():
        if not rbac.can_write_global():
            return jsonify({"error": "当前账号无权触发智能复核"}), 403
        start, end = parse_range(request.args.get("start"), request.args.get("end"))
        if not llm_configured(root):
            return jsonify({"status": "off", "error": "暂未启用智能复核服务"}), 400
        force = request.args.get("force") == "1" or request.form.get("force") == "1"
        status = start_review_job(root, start, end, force=force)
        return jsonify(status), 202

    @app.get("/api/score/llm-status")
    def score_llm_status():
        start, end = parse_range(request.args.get("start"), request.args.get("end"))
        return jsonify(review_status(root, start, end))
