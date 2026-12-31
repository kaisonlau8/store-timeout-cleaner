import csv
import fcntl
import hmac
import io
import json
import logging
import os
import re
import threading
from datetime import date, datetime
from urllib.parse import quote, urlencode
from zoneinfo import ZoneInfo

from flask import Flask, Response, abort, g, jsonify, redirect, render_template, request
from date_ranges import install_date_ranges

from coverage_query import (
    allowed_store_names,
    build_coverage_view,
    collect_store_names,
    coverage_back_href,
    coverage_store_href,
    directory_theaters,
    load_directory,
    scope_data_for_stores,
    store_coverage_detail,
    store_page_href,
    theater_coverage,
    theater_href,
)
from group_keyword import (
    GroupListError,
    KeywordError,
    open_ro,
    query_group_list,
    query_keyword_groups,
)
from group_query import group_events, group_info, local_context
import groups_client
from national_recipients import NationalRecipientStore, render_national_recipients_panel
from privacy_mask import mask_sensitive_obj, mask_sensitive_text
import rbac
from scrm_client import ScrmError
from scrm_sync import sync_from_scrm
from score_query import build_theater_report
from score_rules import display_reason
from score_web import register_score
import timeout_algo
from timeout_query import query_chart, query_meta
import stc_live
from timeout_store import connect, replace_context

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

ROOT = os.path.dirname(os.path.abspath(__file__))
app = Flask(__name__)

# 共享断行过滤器（design-system/linebreak.py 由 sync.sh 同步到 ds/）
from ds.linebreak import ds_wbr_filename, nobreak_tail  # noqa: E402

app.jinja_env.filters["nobreak_tail"] = nobreak_tail
app.jinja_env.filters["ds_wbr_filename"] = ds_wbr_filename
app.jinja_env.filters["display_reason"] = display_reason

# --- 设计系统（antd-lite.css / sprite.svg，由 design-system/sync.sh 同步到 ds/）---
_DS_DIR = os.path.join(ROOT, "ds")
_ds_cache: dict[str, str] = {}


def _ds(name: str) -> str:
    if name not in _ds_cache:
        with open(os.path.join(_DS_DIR, name), encoding="utf-8") as fh:
            _ds_cache[name] = fh.read()
    return _ds_cache[name]


app.jinja_env.globals["ds_css"] = lambda: _ds("antd-lite.css")
app.jinja_env.globals["ds_sprite"] = lambda: _ds("sprite.svg")
app.jinja_env.globals["ds_cards"] = lambda: _ds("cards.js")
app.jinja_env.globals["ds_feedback"] = lambda: _ds("feedback.js")
app.jinja_env.globals["coverage_store_href"] = coverage_store_href
app.jinja_env.globals["store_href"] = store_page_href
app.jinja_env.globals["theater_href"] = theater_href

# --- m-hero SSO (Casdoor): inert unless MHERO_AUTH[_CLEANER]=audit|on is set (see docs/SSO_CASDOOR.md) ---
from mhero_auth.flask_adapter import init_app as _mhero_auth_init
SUPERVISOR_WRITE_PATHS = list(rbac.SUPERVISOR_WRITE_PATHS)
ADMIN_PATHS = list(rbac.ADMIN_PATHS)
USER_GET_PATHS = list(rbac.USER_GET_PATHS)
_mhero_auth_init(
    app,
    "cleaner",
    default_mode="off",
    public_paths=["/api/internal/groups-refresh"],
    public_get_paths=["/static/brand/*"],
    admin_paths=ADMIN_PATHS,
    supervisor_write_paths=SUPERVISOR_WRITE_PATHS,
    user_get_paths=USER_GET_PATHS,
    userbar=True,
)
install_date_ranges(app)
from weekly_report_web import register_weekly_reports
register_weekly_reports(app)
app.config["MAX_CONTENT_LENGTH"] = 32 * 1024 * 1024
# 开发环境可用 CLEANER_DB_PATH / CLEANER_DATA_FILE 指向真实数据副本；默认不变
DATA_FILE = os.environ.get("CLEANER_DATA_FILE") or os.path.join(ROOT, "data.json")
GROUPS_DB_PATH = os.environ.get("CLEANER_DB_PATH") or os.path.join(ROOT, "timeout.db")
LOCK_FILE = os.path.join(ROOT, ".sync.lock")
SHANGHAI = ZoneInfo("Asia/Shanghai")
CUTOFF_DATE = datetime(2026, 5, 1, tzinfo=SHANGHAI)
_SYNC_LOCK = threading.Lock()


def _acquire_sync_lock():
    if not _SYNC_LOCK.acquire(blocking=False):
        raise ScrmError("正在同步，请稍候")
    lock_fh = open(LOCK_FILE, "w")
    try:
        fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock_fh.close()
        _SYNC_LOCK.release()
        raise ScrmError("正在同步，请稍候")
    return lock_fh


def _release_sync_lock(lock_fh):
    fcntl.flock(lock_fh, fcntl.LOCK_UN)
    lock_fh.close()
    _SYNC_LOCK.release()


def save_data(stats, summary):
    # data.json 只保留汇总统计；同步结果里的明细和员工姓名不落盘。
    summary = {
        key: value
        for key, value in (summary or {}).items()
        if key not in {"all_rows", "filter_rows", "employee_names", "employee_ids", "robot_chat_ids"}
    }
    data = {
        "updated_at": datetime.now(SHANGHAI).strftime("%Y-%m-%d %H:%M:%S"),
        "stats": stats,
        "summary": summary,
    }
    tmp = DATA_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, DATA_FILE)


def _save_group_context(result: dict) -> None:
    conn = connect(_db_path())
    try:
        replace_context(
            conn,
            robot_chat_ids=result.get("robot_chat_ids") or [],
            employee_ids=result.get("employee_ids") or [],
            group_rows=result.get("all_rows") or [],
            employee_names=result.get("employee_names") or {},
        )
        conn.commit()
    finally:
        conn.close()


def _run_group_and_timeout():
    result = sync_from_scrm(ROOT)
    stats = compute_stats(result["all_rows"], result["filter_rows"])
    summary = result["summary"]
    try:
        _save_group_context(result)
    except Exception:
        logging.exception("保存群-门店映射失败，拉群覆盖数据仍会保存")
    save_data(stats, summary)
    return summary


def run_sync():
    """定时任务：先同步客户群，再拉会话存档按规则计算超时（同一时刻 00:00 / 12:00）。"""
    lock_fh = _acquire_sync_lock()
    try:
        summary = _run_group_and_timeout()
        try:
            summary["timeout"] = timeout_algo.run(ROOT, label="cron")
        except Exception:
            logging.exception("超时计算失败，拉群覆盖数据已保存")
        return summary
    finally:
        _release_sync_lock(lock_fh)


def run_timeout_sync(**kw):
    lock_fh = _acquire_sync_lock()
    try:
        return timeout_algo.run(ROOT, **kw)
    finally:
        _release_sync_lock(lock_fh)


_GROUPS_WATCH_LOCK = threading.Lock()
_GROUPS_WATCH_COND = threading.Condition(_GROUPS_WATCH_LOCK)
_GROUPS_WATCH_STATE = {"checked_at": 0.0, "sig": None, "running": False, "last_result": None}
_GROUPS_WATCHER_STOP = threading.Event()
_GROUPS_WATCHER_THREAD: threading.Thread | None = None


def _resolve_groups_export_file():
    from pathlib import Path as _Path

    if os.environ.get("MHERO_GROUPS_DISABLE", "").strip().lower() in ("1", "true", "yes"):
        return None
    raw = os.environ.get("MHERO_GROUPS_EXPORT_PATH", "").strip()
    if raw:
        gp = _Path(raw).expanduser()
        return gp if gp.is_file() else None
    return groups_client._resolve_export_path()


def maybe_refresh_from_groups_export(
    *,
    min_interval: float = 0.0,
    async_run: bool = False,
    wait_running: bool = True,
    force: bool = False,
) -> bool:
    """当统一分群快照（store_groups.json）更新时，轻量增量重算本地门店归属与 data.json。

    - 通过文件 (mtime_ns, size) 判断变更，无变更时仅为一次微秒级 stat；
    - 有变更时默认同步完成增量更新（~0.1s），确保首次页面访问即刻看到最新归属，不返回陈旧数据；
    - 并发请求若命中正在执行的刷新，等待其完成（最多 3 秒）后再继续查询。
    """
    gp = _resolve_groups_export_file()
    if gp is None:
        return False
    db_file = _db_path()
    if not db_file or not os.path.isfile(db_file):
        return False
    import time as _time
    from pathlib import Path as _Path

    now_mono = _time.monotonic()
    with _GROUPS_WATCH_COND:
        if _GROUPS_WATCH_STATE["running"]:
            if not async_run and wait_running:
                _GROUPS_WATCH_COND.wait(timeout=3.0)
            return False
        if not force and min_interval > 0 and (now_mono - float(_GROUPS_WATCH_STATE["checked_at"])) < min_interval:
            return False
        _GROUPS_WATCH_STATE["checked_at"] = now_mono
        try:
            st = gp.stat()
            if not gp.is_file():
                return False
            sig = (str(gp), st.st_mtime_ns, st.st_size)
        except OSError:
            return False
        if not force and sig == _GROUPS_WATCH_STATE["sig"]:
            return False
        _GROUPS_WATCH_STATE["running"] = True

    def _worker() -> None:
        ok = False
        result = None
        try:
            lock_fh = _acquire_sync_lock()
            try:
                from scripts.clean_stores_and_regions import clean_database

                data_p = _Path(DATA_FILE) if DATA_FILE else None
                result = clean_database(
                    _Path(db_file),
                    groups_export=_Path(sig[0]),
                    data_json_path=data_p,
                    backup_dir=None,
                    dry_run=False,
                    force_rebuild_data=force,
                )
                groups_client.load_snapshot(force=True)
                ok = True
                if result.get("chat_updated") or result.get("events_updated") or result.get("data_rebuilt"):
                    logging.info(
                        "synced attribution from store_groups.json: chat_updated=%s events_updated=%s data_rebuilt=%s",
                        result.get("chat_updated", 0),
                        result.get("events_updated", 0),
                        result.get("data_rebuilt", False),
                    )
            finally:
                _release_sync_lock(lock_fh)
        except ScrmError:
            # 正在跑 SCRM 同步时直接跳过，等下次检查
            pass
        except Exception:
            logging.exception("auto refresh from store_groups.json failed")
        finally:
            with _GROUPS_WATCH_COND:
                if ok:
                    _GROUPS_WATCH_STATE["sig"] = sig
                    _GROUPS_WATCH_STATE["last_result"] = result
                _GROUPS_WATCH_STATE["running"] = False
                _GROUPS_WATCH_COND.notify_all()

    if async_run:
        t = threading.Thread(target=_worker, name="stc-groups-refresh", daemon=True)
        t.start()
    else:
        _worker()
    return True


def start_groups_watcher(*, interval_seconds: float = 3.0) -> bool:
    """启动轻量后台轮询线程，在无人访问页面时也能自动感知 store_groups.json 变更并同步。"""
    global _GROUPS_WATCHER_THREAD
    if os.environ.get("STC_GROUPS_WATCHER_DISABLE", "").strip().lower() in ("1", "true", "yes"):
        return False
    if _resolve_groups_export_file() is None:
        return False
    with _GROUPS_WATCH_LOCK:
        if _GROUPS_WATCHER_THREAD is not None and _GROUPS_WATCHER_THREAD.is_alive():
            return False
        interval = max(1.0, float(interval_seconds))
        _GROUPS_WATCHER_STOP.clear()

        def _loop() -> None:
            while not _GROUPS_WATCHER_STOP.is_set():
                try:
                    maybe_refresh_from_groups_export(min_interval=0.0, async_run=False)
                except Exception:  # noqa: BLE001
                    logging.exception("background groups export watcher error")
                _GROUPS_WATCHER_STOP.wait(interval)

        t = threading.Thread(target=_loop, name="stc-groups-watcher", daemon=True)
        t.start()
        _GROUPS_WATCHER_THREAD = t
        return True


def stop_groups_watcher() -> None:
    _GROUPS_WATCHER_STOP.set()


def _authorized_internal_groups_refresh() -> bool:
    s = getattr(g, "mhero_session", None)
    if s is not None and getattr(s, "role", "") == "admin" and getattr(s, "via", "") in ("session", "oidc", "service-token"):
        return True
    remote = (request.remote_addr or "").strip()
    if remote not in ("127.0.0.1", "::1"):
        return False
    expected = os.environ.get("MHERO_GROUPS_TOKEN", "").strip()
    auth_header = (request.headers.get("Authorization") or "").strip()
    bearer = auth_header[7:].strip() if auth_header.lower().startswith("bearer ") else ""
    if expected:
        return bool(bearer) and hmac.compare_digest(bearer, expected)
    # 未配置共享令牌时仅允许直连本机（拒绝经反代透传的外部请求）
    if request.headers.get("X-Forwarded-For") or request.headers.get("X-Real-IP") or request.headers.get("CF-Connecting-IP"):
        return False
    return True


@app.post("/api/internal/groups-refresh")
def api_internal_groups_refresh():
    """接收门店与用户分群系统的实时变更推送，立即同步本地归属与统计缓存。"""
    if not _authorized_internal_groups_refresh():
        return jsonify({"ok": False, "error": "forbidden"}), 403
    body = request.get_json(silent=True) or {}
    force = bool(body.get("force"))
    refreshed = maybe_refresh_from_groups_export(min_interval=0.0, async_run=False, force=force)
    with _GROUPS_WATCH_LOCK:
        last_res = dict(_GROUPS_WATCH_STATE["last_result"]) if isinstance(_GROUPS_WATCH_STATE.get("last_result"), dict) else None
    return jsonify({"ok": True, "refreshed": refreshed, "result": last_res})


@app.before_request
def _enforce_role_route_guards():
    """纵深防御：即使认证中间件关闭但请求上下文带有非管理员会话，也严格执行五级角色路由边界。"""
    path = request.path or ""
    if path.startswith(("/static/", "/_auth/", "/api/internal/")) or path == "/favicon.ico":
        return None
    s = getattr(g, "mhero_session", None)
    if s is None:
        return None
    role = rbac.current_role(s)
    if role == "admin":
        return None
    method = request.method.upper()
    safe = method in rbac.SAFE_METHODS

    denied = False
    if role == "readonly_admin":
        if not safe:
            denied = True
    elif role == "supervisor":
        if rbac.match_paths(path, ADMIN_PATHS):
            denied = True
        elif not safe and not rbac.match_paths(path, SUPERVISOR_WRITE_PATHS):
            denied = True
    elif role == "store":
        if not safe or rbac.match_paths(path, rbac.STORE_FORBIDDEN_PATHS):
            denied = True
    elif role == "user":
        if not safe or not rbac.match_paths(path, USER_GET_PATHS):
            denied = True
    else:
        denied = True

    if denied:
        msg = rbac.forbidden_message_for_role(role, method)
        if rbac.wants_json():
            return jsonify({"ok": False, "error": msg}), 403
        return Response(f"403 权限不足：{msg}", status=403, mimetype="text/plain; charset=utf-8")
    return None


@app.before_request
def _watch_groups_export():
    if request.method == "GET" and not request.path.startswith(("/static/", "/favicon.ico", "/_auth/", "/api/internal/")):
        maybe_refresh_from_groups_export(min_interval=0.0, async_run=False)


def _is_admin() -> bool:
    return rbac.is_admin()


def _can_view_admin_rules() -> bool:
    return _is_admin() or rbac.is_readonly_admin()


_national_recipients_store = NationalRecipientStore()


def _actor() -> str:
    from flask import g
    s = getattr(g, "mhero_session", None)
    raw = (
        getattr(s, "display", "") or getattr(s, "dn", "") or getattr(s, "name", "") or "admin"
    ) if s else "admin"
    return _national_recipients_store.resolve_name(raw)


def _actor_role() -> str:
    from flask import g
    s = getattr(g, "mhero_session", None)
    if s is not None:
        return "admin" if bool(getattr(s, "ga", False)) else (getattr(s, "role", "") or "user")
    return "admin"


def _can_edit_group_assignments() -> bool:
    return rbac.can_edit_group_assignments()


def _store_scope() -> dict | None:
    return rbac.resolve_store_scope(db_path=_db_path())


@app.context_processor
def _inject_admin():
    try:
        is_adm = _is_admin()
        return {
            "is_admin": is_adm,
            "can_view_config": is_adm or rbac.can_view_config(),
            "can_view_details": rbac.can_view_details(),
            "can_export": rbac.can_view_exports(),
            "can_edit_rules": is_adm,
            "current_role": rbac.current_role(),
        }
    except Exception:
        return {
            "is_admin": False,
            "can_view_config": False,
            "can_view_details": False,
            "can_export": False,
            "can_edit_rules": False,
            "current_role": "",
        }


NON_KPI_TAG = '<span class="ant-tag ant-tag-warning kpi-off" title="该规则只在超时机器人中展示，不计入 KPI/评分">仅展示，不计 KPI</span>'


@app.context_processor
def _inject_kpi():
    try:
        _keys, names = timeout_algo.non_kpi_rules(ROOT, db_path=_db_path())
    except Exception:
        names = set()
    return {"non_kpi_names": sorted(names)}


@app.template_filter("dept_leaf")
def _dept_leaf(value):
    parts = [part.strip() for part in str(value or "").split("/") if part.strip()]
    return parts[-1] if parts else ""


@app.template_filter("minute_time")
def _minute_time(value):
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text
    return parsed.strftime("%Y-%m-%d %H:%M")


@app.template_filter("kpi_tag")
def _kpi_tag(rule_name):
    from markupsafe import Markup
    try:
        names = timeout_algo.non_kpi_rules(ROOT, db_path=_db_path())[1]
    except Exception:
        return Markup("")
    parts = [n.strip() for n in str(rule_name or "").split(" / ")]
    return Markup(" " + NON_KPI_TAG) if any(p in names for p in parts) else Markup("")


try:
    timeout_algo.open_db(ROOT).close()  # 建表/迁移/播种规则
except Exception:
    logging.exception("初始化超时规则表失败")


def _data_path() -> str:
    return os.environ.get("CLEANER_DATA_FILE") or DATA_FILE


def _db_path() -> str:
    return os.environ.get("CLEANER_DB_PATH") or GROUPS_DB_PATH


def load_data():
    path = _data_path()
    if not os.path.exists(path):
        return None
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def parse_ct(row):
    ct = row.get("create_time")
    if not ct:
        return None
    if isinstance(ct, datetime):
        if ct.tzinfo is None:
            return ct.replace(tzinfo=SHANGHAI)
        return ct
    try:
        dt = datetime.fromisoformat(str(ct))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=SHANGHAI)
    return dt


def build_monthly_stats(rows):
    months = {}
    for r in rows:
        ct = parse_ct(r)
        if ct is None:
            continue
        month_key = ct.strftime("%Y-%m")
        if month_key not in months:
            months[month_key] = {"count": 0, "stores": {}}
        months[month_key]["count"] += 1
        store = r["store"]
        months[month_key]["stores"][store] = months[month_key]["stores"].get(store, 0) + 1
    return months


def compute_stats(all_rows, filter_rows):
    all_valid = [r for r in all_rows if r.get("store")]
    filter_valid = [r for r in filter_rows if r.get("store")]

    def store_counts(rows):
        stats = {}
        for r in rows:
            store = r["store"]
            stats[store] = stats.get(store, 0) + 1
        return dict(sorted(stats.items(), key=lambda x: -x[1]))

    all_store_stats = store_counts(all_valid)
    filter_store_stats = store_counts(filter_valid)
    all_after = [r for r in all_valid if parse_ct(r) and parse_ct(r) >= CUTOFF_DATE]
    filter_after = [r for r in filter_valid if parse_ct(r) and parse_ct(r) >= CUTOFF_DATE]

    all_months_raw = build_monthly_stats(all_valid)
    filter_months_raw = build_monthly_stats(filter_valid)
    all_keys = sorted(set(all_months_raw) | set(filter_months_raw))
    years = sorted({m.split("-")[0] for m in all_keys})

    monthly_data = {}
    for month in all_keys:
        all_m = all_months_raw.get(month, {})
        filter_m = filter_months_raw.get(month, {})
        monthly_data[month] = {
            "all": {
                "group_count": all_m.get("count", 0),
                "store_count": len(all_m.get("stores", {})),
                "store_stats": dict(sorted(all_m.get("stores", {}).items(), key=lambda x: -x[1])),
            },
            "filter": {
                "group_count": filter_m.get("count", 0),
                "store_count": len(filter_m.get("stores", {})),
                "store_stats": dict(sorted(filter_m.get("stores", {}).items(), key=lambda x: -x[1])),
            },
        }

    return {
        "national": {
            "all": {
                "group_count": len(all_valid),
                "store_count": len(all_store_stats),
                "store_stats": all_store_stats,
            },
            "filter": {
                "group_count": len(filter_valid),
                "store_count": len(filter_store_stats),
                "store_stats": filter_store_stats,
            },
        },
        "after_may1": {
            "all": {
                "group_count": len(all_after),
                "store_count": len(store_counts(all_after)),
                "store_stats": store_counts(all_after),
            },
            "filter": {
                "group_count": len(filter_after),
                "store_count": len(store_counts(filter_after)),
                "store_stats": store_counts(filter_after),
            },
        },
        "monthly": {
            "months": all_keys,
            "years": years,
            "data": monthly_data,
        },
    }


@app.route("/")
def index():
    scope = _store_scope()
    if scope is not None and scope["empty"]:
        return render_template("index.html", has_data=False, data=None, coverage=None, store_unbound=True)
    data = load_data()
    coverage = None
    allowed = scope["names"] if scope is not None else None
    if data is not None:
        if allowed is not None:
            data = scope_data_for_stores(data, allowed)
        coverage = build_coverage_view(
            data,
            request.args.get("theater") or request.args.get("region") or "",
            request.args.get("q") or "",
            _db_path(),
            segment=request.args.get("segment") or "",
            allowed_stores=allowed,
        )
    return render_template("index.html", has_data=data is not None, data=data, coverage=coverage, store_unbound=False)


@app.route("/api/segments")
def api_segments():
    scope = _store_scope()
    if scope is not None:
        return jsonify({"segments": []})
    return jsonify({"segments": groups_client.list_segments()})


@app.route("/theater/<theater>")
@app.route("/region/<theater>")
def theater_page(theater):
    start, end = g.date_range
    db_path = _db_path()
    scope = _store_scope()
    if scope is not None:
        if scope["empty"] or theater not in scope["theaters"]:
            abort(403)
    allowed = scope["names"] if scope is not None else None
    report = build_theater_report(ROOT, theater, start, end, allowed_stores=allowed, db_path=db_path)
    known = set(directory_theaters(db_path)) | {
        (row.get("theater") or "").strip() for row in report.get("stores") or [] if (row.get("theater") or "").strip()
    }
    back_href = "/?" + urlencode(
        {"theater": theater, "start": start.isoformat(), "end": end.isoformat()}
    )
    if theater not in known:
        return (
            render_template(
                "theater.html",
                theater=theater,
                not_found=True,
                back_href=back_href,
                start=start.isoformat(),
                end=end.isoformat(),
                nav_active="coverage",
            ),
            404,
        )

    coverage = theater_coverage(db_path, theater)
    cov_stores = coverage["stores"]
    cov_unassigned = coverage["unassigned"]
    if allowed is not None:
        cov_stores = [row for row in cov_stores if row["name"] in allowed]
        cov_unassigned = []
    elif not rbac.can_view_details():
        cov_unassigned = []
    rows_by_name = {
        row["name"]: {
            "name": row["name"],
            "group_count": int(row["group_count"] or 0),
            "robot_count": int(row["robot_count"] or 0),
            "kpi_counted": 0,
        }
        for row in cov_stores
    }
    for row in report.get("stores") or []:
        name = row.get("name") or ""
        if not name:
            continue
        item = rows_by_name.setdefault(
            name, {"name": name, "group_count": 0, "robot_count": 0, "kpi_counted": 0}
        )
        item["kpi_counted"] = int(row.get("valid") or 0)
    rows = list(rows_by_name.values())
    code_by_name = groups_client.canonical_store_codes_by_name()
    for row in rows:
        groups = int(row["group_count"] or 0)
        robots = int(row["robot_count"] or 0)
        row["coverage"] = f"{robots / groups * 100:.1f}%" if groups else "—"
        row["code"] = code_by_name.get(row["name"]) or groups_client.resolve_store_code(row["name"])
    rows.sort(key=lambda row: (-row["kpi_counted"], -row["group_count"], row["name"]))
    total_groups = (
        sum(int(r["group_count"]) for r in rows)
        if allowed is not None
        else int(coverage["group_count"])
    )
    total_robots = (
        sum(int(r["robot_count"]) for r in rows)
        if allowed is not None
        else int(coverage["robot_count"])
    )
    summary = {
        "store_count": len(rows),
        "group_count": total_groups,
        "robot_count": total_robots,
        "kpi_counted": int(report.get("kpi_counted") or 0),
        "display_only": report.get("display_only"),
        "display_only_rules": list(report.get("display_only_rules") or []),
        "display_only_state": report.get("display_only_state") or "none",
    }
    summary["coverage"] = (
        f"{summary['robot_count'] / summary['group_count'] * 100:.1f}%"
        if summary["group_count"]
        else "—"
    )
    return render_template(
        "theater.html",
        theater=theater,
        not_found=False,
        back_href=back_href,
        start=start.isoformat(),
        end=end.isoformat(),
        summary=summary,
        rows=rows,
        unassigned=cov_unassigned,
        nav_active="coverage",
    )


@app.route("/coverage/store")
def coverage_store_page():
    if not rbac.can_view_details():
        abort(403)
    name = (request.args.get("name") or "").strip()
    scope = _store_scope()
    if scope is not None:
        if scope["empty"] or not name or not rbac.store_scope_allows_store(scope, store_name=name):
            abort(403)
    return redirect(coverage_store_href(name, request.args.get("theater"), request.args.get("q")) if name else "/", code=302)


def _render_store_page(store_key: str, *, canonical_code: str = ""):
    if not rbac.can_view_details():
        abort(403)
    host_header = _request_host_header()
    directory = load_directory(_db_path())
    data = load_data()
    names = {row["name"] for row in directory} | collect_store_names(data)
    code_to_dir_name = {
        str(row["code"]).strip().upper(): row["name"]
        for row in directory
        if row.get("code") and row.get("name")
    }
    name_to_dir_code = {
        row["name"]: str(row["code"]).strip().upper()
        for row in directory
        if row.get("code") and row.get("name")
    }

    code = str(canonical_code or "").strip().upper()
    store_info: dict = {}
    if code:
        store_info = groups_client.lookup_store_detail(code, host_header=host_header)
        name = (
            store_info.get("name")
            or code_to_dir_name.get(code)
            or (store_key if store_key in names else "")
        )
    else:
        name = store_key if store_key in names else code_to_dir_name.get(str(store_key or "").strip().upper(), store_key)
        code = name_to_dir_code.get(name, "") or groups_client.resolve_store_code(name)
        if not code and store_key and store_key != name:
            code = groups_client.resolve_store_code(store_key)
        if code:
            store_info = groups_client.lookup_store_detail(code, host_header=host_header)
            if store_info.get("name") and name not in names:
                name = store_info["name"]

    scope = _store_scope()
    if scope is not None:
        if scope["empty"] or not rbac.store_scope_allows_store(scope, store_code=code, store_name=name):
            abort(403)

    cross_links = (
        store_info.get("cross_links")
        or (groups_client.build_store_cross_links(code, current_system="cleaner", host_header=host_header) if code else [])
    )

    theater = (request.args.get("theater") or "").strip()
    q = (request.args.get("q") or "").strip()
    filters = {key: (request.args.get(key) or "").strip() for key in ("group_from", "group_to", "date_from", "date_to")}
    filters["date_from"], filters["date_to"] = (d.isoformat() for d in g.date_range)
    for key, value in filters.items():
        if value:
            try:
                filters[key] = date.fromisoformat(value).isoformat()
            except ValueError:
                abort(400, description="日期格式应为 YYYY-MM-DD")

    detail = None
    db_path = _db_path()
    available = os.path.isfile(db_path)
    if available and name:
        conn = open_ro(db_path)
        try:
            detail = store_coverage_detail(conn, name, q=q, **filters)
        finally:
            conn.close()
    if detail is None and name and name in names:
        national = ((data or {}).get("stats") or {}).get("national") or {}
        group_count = int(((national.get("all") or {}).get("store_stats") or {}).get(name) or 0)
        robot_count = int(((national.get("filter") or {}).get("store_stats") or {}).get(name) or 0)
        detail = {
            "store": name,
            "theater": store_info.get("region") or "",
            "group_count": group_count,
            "robot_count": robot_count,
            "pending_count": max(0, group_count - robot_count),
            "pending": [],
            "robot": [],
            "events": [],
            "excluded": [],
            "snapshot_only": True,
        }
    if detail is not None:
        if not detail.get("theater") and store_info.get("region"):
            detail["theater"] = store_info["region"]
        all_group_rows = list(detail.get("pending") or []) + list(detail.get("robot") or [])
        if all_group_rows:
            entities_map = groups_client.load_groups_entities_map(
                [r.get("room_id") or "" for r in all_group_rows],
                host_header=host_header,
            )
            for row in all_group_rows:
                ent = entities_map.get(str(row.get("room_id") or "").strip()) or {"owners": [], "vehicles": []}
                row["linked_owners"] = ent["owners"]
                row["linked_vehicles"] = ent["vehicles"]

    reset_href = (
        store_page_href(name or code, code=code, theater=theater, q=request.args.get("back_q") or "")
        if (code or name)
        else "/"
    )
    return render_template(
        "coverage_store.html",
        detail=detail,
        name=name or code,
        store_code=code,
        store_info=store_info,
        cross_links=cross_links,
        available=available,
        back_href=coverage_back_href(theater, request.args.get("back_q") or ""),
        q=q,
        filters=filters,
        reset_href=reset_href,
        nav_active="coverage",
    )


@app.route("/stores/<store_code>")
def store_by_code_page(store_code):
    return _render_store_page(store_code, canonical_code=store_code)


@app.route("/store/<path:store_key>")
def store_page(store_key):
    return _render_store_page(store_key)


def _export_allowed(data, *, allowed_stores: set[str] | None = None):
    if data is None:
        return None
    return allowed_store_names(
        data,
        request.args.get("theater") or request.args.get("region") or "",
        request.args.get("q") or "",
        _db_path(),
        segment=request.args.get("segment") or "",
        allowed_stores=allowed_stores,
    )


def _rule_name(rule_id: str) -> str:
    rule_id = (rule_id or "").strip()
    db_path = _db_path()
    if not rule_id or not os.path.isfile(db_path):
        return ""
    try:
        conn = open_ro(db_path)
    except Exception:
        return ""
    try:
        row = None
        has_calc = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='calc_rule'"
        ).fetchone()
        if has_calc:
            row = conn.execute(
                "SELECT name AS rule_name FROM calc_rule WHERE rule_key=? "
                "ORDER BY effective_from DESC, id DESC LIMIT 1",
                (rule_id,),
            ).fetchone()
        if row is None:
            row = conn.execute(
                "SELECT rule_name FROM timeout_rule WHERE rule_id=? LIMIT 1", (rule_id,)
            ).fetchone()
        if row is None:
            row = conn.execute(
                "SELECT rule_name FROM timeout_event WHERE rule_id=? "
                "ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (rule_id,),
            ).fetchone()
    except Exception:
        return ""
    finally:
        conn.close()
    return (row["rule_name"] or "") if row is not None else ""


@app.route("/timeout")
def timeout_page():
    scope = _store_scope()
    if scope is not None and scope["empty"]:
        return render_template(
            "timeout.html",
            has_data=False,
            data=None,
            start=g.date_range[0].isoformat(),
            end=g.date_range[1].isoformat(),
            rule_id="",
            rule_name="",
            clear_rule_href="/timeout",
            store_unbound=True,
        )
    data = load_data()
    rule_id = (request.args.get("rule_id") or "").strip()[:120]
    rule_name = _rule_name(rule_id) if rule_id else ""
    clear_pairs = [
        (key, value)
        for key, value in request.args.items(multi=True)
        if key != "rule_id"
    ]
    clear_href = request.path + ("?" + urlencode(clear_pairs) if clear_pairs else "")
    return render_template(
        "timeout.html",
        has_data=data is not None,
        data=data,
        start=g.date_range[0].isoformat(),
        end=g.date_range[1].isoformat(),
        rule_id=rule_id,
        rule_name=rule_name or ("已选规则" if rule_id else ""),
        clear_rule_href=clear_href,
        store_unbound=False,
    )


@app.route("/parse")
def parse_gone():
    return redirect("/", code=301)


@app.route("/api/export")
def export_csv():
    if not rbac.can_view_exports():
        return jsonify({"error": "当前账号无权导出明细数据"}), 403
    scope_perm = _store_scope()
    if scope_perm is not None and scope_perm["empty"]:
        return jsonify({"error": "当前门店账号尚未绑定门店，无法导出"}), 403
    scope = request.args.get("scope", "national")
    dataset = request.args.get("dataset", "all")
    data = load_data()
    if not data:
        return jsonify({"error": "暂无数据，请等待定时同步完成"}), 400

    store_stats = data["stats"].get(scope, {}).get(dataset, {}).get("store_stats", {})
    allowed = _export_allowed(data, allowed_stores=scope_perm["names"] if scope_perm is not None else None)
    if allowed is not None:
        store_stats = {name: count for name, count in store_stats.items() if name in allowed}
    if not store_stats:
        return jsonify({"error": "没有可导出的数据"}), 400

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["排名", "门店名称", "群数量"])
    for idx, (store, count) in enumerate(store_stats.items(), 1):
        writer.writerow([idx, mask_sensitive_text(store), count])

    filename_map = {
        ("national", "all"): "全国全量各店群数量",
        ("national", "filter"): "全国已拉机器人各店群数量",
        ("after_may1", "all"): "5月1日后全量各店群数量",
        ("after_may1", "filter"): "5月1日后已拉机器人各店群数量",
    }
    filename = filename_map.get((scope, dataset), "各店群数量") + ".csv"
    return Response(
        output.getvalue().encode("utf-8-sig"),
        mimetype="text/csv; charset=utf-8-sig",
        headers={"Content-Disposition": "attachment; filename*=UTF-8''" + quote(filename)},
    )


@app.route("/api/export-all")
def export_all_csv():
    if not rbac.can_view_exports():
        return jsonify({"error": "当前账号无权导出明细数据"}), 403
    scope_perm = _store_scope()
    if scope_perm is not None and scope_perm["empty"]:
        return jsonify({"error": "当前门店账号尚未绑定门店，无法导出"}), 403
    data = load_data()
    if not data:
        return jsonify({"error": "暂无数据，请等待定时同步完成"}), 400

    all_stats = data["stats"]["national"]["all"]["store_stats"]
    filter_stats = data["stats"]["national"]["filter"]["store_stats"]
    all_stores = set(all_stats) | set(filter_stats)
    allowed = _export_allowed(data, allowed_stores=scope_perm["names"] if scope_perm is not None else None)
    if allowed is not None:
        all_stores &= allowed

    rows = []
    for store in all_stores:
        all_count = all_stats.get(store, 0)
        filter_count = filter_stats.get(store, 0)
        remaining = all_count - filter_count
        rate = f"{filter_count / all_count * 100:.1f}%" if all_count else "-"
        rows.append((store, all_count, filter_count, rate, remaining))
    rows.sort(key=lambda x: x[4], reverse=True)

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["序号", "店名", "全量群数", "拉机器人群数", "拉群率", "剩余待拉群数"])
    for idx, (store, all_count, filter_count, rate, remaining) in enumerate(rows, 1):
        writer.writerow([idx, mask_sensitive_text(store), all_count, filter_count, rate, remaining])

    return Response(
        output.getvalue().encode("utf-8-sig"),
        mimetype="text/csv; charset=utf-8-sig",
        headers={"Content-Disposition": "attachment; filename*=UTF-8''" + quote("门店群数量总表.csv")},
    )


@app.route("/api/timeout/meta")
def timeout_meta_api():
    scope = _store_scope()
    allowed = scope["names"] if scope is not None else None
    return jsonify(query_meta(ROOT, allowed_stores=allowed, db_path=_db_path()))


@app.route("/api/timeout/chart")
def timeout_chart_api():
    scope_perm = _store_scope()
    allowed = scope_perm["names"] if scope_perm is not None else None
    payload = query_chart(
        ROOT,
        scope=request.args.get("scope") or "national",
        ident=request.args.get("id") or "",
        grain=request.args.get("grain") or "month",
        start=g.date_range[0].isoformat(),
        end=g.date_range[1].isoformat(),
        theater=request.args.get("theater") or "",
        q=request.args.get("q") or "",
        rule_id=request.args.get("rule_id") or "",
        allowed_stores=allowed,
        db_path=_db_path(),
    )
    return jsonify(payload)


_ROOM_RE = re.compile(r"^[A-Za-z0-9_\-]{6,80}$")


def _request_host_header() -> str:
    return (request.headers.get("X-Forwarded-Host") or request.host or "").strip()


@app.route("/group/<room_id>")
def group_page(room_id):
    if not rbac.can_view_details():
        abort(403)
    start, end = (day.isoformat() for day in g.date_range)
    db = _db_path()
    scope = _store_scope()
    if scope is not None:
        if scope["empty"] or not rbac.store_scope_allows_room(scope, room_id, db_path=db):
            abort(403)
    info = None
    groups = {"kpi_counted": [], "kpi_excluded": [], "display_only": []}
    if _ROOM_RE.match(room_id) and os.path.isfile(db):
        conn = open_ro(db)
        try:
            info = group_info(conn, room_id)
            if info is not None:
                groups = group_events(os.path.dirname(os.path.abspath(db)), conn, room_id, *g.date_range)
        finally:
            conn.close()
    if info is None:
        return (
            render_template(
                "group.html",
                info=None,
                groups=None,
                counts=None,
                latest="",
                linked_owners=[],
                linked_vehicles=[],
                start=start,
                end=end,
                back_href="/",
                back_label="拉群覆盖",
                nav_active="coverage",
            ),
            404,
        )
    entities = groups_client.load_group_entities(room_id, host_header=_request_host_header())
    counts = {key: len(value) for key, value in groups.items()}
    latest = max(
        (event.get("created_at") or "" for items in groups.values() for event in items),
        default="",
    )
    if info.get("store"):
        back_href = store_page_href(info["store"], start=start, end=end)
        back_label = info["store"]
    else:
        back_href, back_label = "/", "拉群覆盖"
    return render_template(
        "group.html",
        info=info,
        groups=groups,
        counts=counts,
        latest=latest,
        linked_owners=entities["owners"],
        linked_vehicles=entities["vehicles"],
        start=start,
        end=end,
        back_href=back_href,
        back_label=back_label,
        nav_active="coverage",
    )


@app.route("/api/group/<room_id>/context")
def group_context_api(room_id):
    if not rbac.can_view_details():
        return jsonify({"error": "当前账号无权查看聊天上下文"}), 403
    if not _ROOM_RE.match(room_id):
        abort(400)
    db = _db_path()
    scope = _store_scope()
    if scope is not None:
        if scope["empty"] or not rbac.store_scope_allows_room(scope, room_id, db_path=db):
            return jsonify({"error": "无权查看其他门店的聊天上下文"}), 403
    at = (request.args.get("at") or "").strip()
    if not re.match(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$", at):
        abort(400)
    try:
        minutes = int(request.args.get("minutes") or 30)
    except ValueError:
        minutes = 30
    minutes = min(max(minutes, 1), 240)
    msg_id = (request.args.get("msg_id") or "").strip()[:120]
    local = {"messages": [], "source": "local"}
    if os.path.isfile(db):
        conn = open_ro(db)
        try:
            robot_ids = {part.strip() for part in os.environ.get("SCRM_ROBOT_USERIDS", "").split(",") if part.strip()}
            try:
                employee_ids = [row["userid"] for row in conn.execute("SELECT userid FROM employee")]
            except Exception:
                employee_ids = []
            local = local_context(conn, room_id, msg_id, at, minutes, employee_ids, robot_ids)
        except Exception:
            logging.exception("读取本地聊天上下文失败")
            local = {"messages": [], "source": "local"}
        finally:
            conn.close()
    if local.get("messages"):
        local["source"] = "local"
        return jsonify(mask_sensitive_obj(local, skip_keys=("room_id", "msg_id", "userid")))
    try:
        payload = dict(stc_live.chat_context(ROOT, room_id, at, minutes, msg_id=msg_id) or {})
        payload["source"] = "scrm"
        return jsonify(mask_sensitive_obj(payload, skip_keys=("room_id", "msg_id", "userid")))
    except Exception:
        logging.exception("拉取群聊上下文失败")
        return jsonify({"error": "暂时取不到聊天记录，请稍后重试"}), 502


@app.route("/api/timeout/events")
def timeout_events_api():
    if not rbac.can_view_details():
        return jsonify({"error": "当前账号无权查看超时消息明细"}), 403
    db = _db_path()
    scope = _store_scope()
    req_store = (request.args.get("store") or "").strip()
    req_room = (request.args.get("room_id") or "").strip()
    if scope is not None:
        if scope["empty"]:
            return jsonify({"total": 0, "events": []})
        if req_store and not rbac.store_scope_allows_store(scope, store_name=req_store):
            return jsonify({"error": "无权查看其他门店的超时消息明细"}), 403
        if req_room and not rbac.store_scope_allows_room(scope, req_room, db_path=db):
            return jsonify({"error": "无权查看其他门店的超时消息明细"}), 403
    if not os.path.isfile(db):
        return jsonify({"total": 0, "events": []})
    try:
        limit = max(1, min(500, int(request.args.get("limit") or 200)))
        offset = max(0, int(request.args.get("offset") or 0))
    except ValueError:
        abort(400)
    conn = open_ro(db)
    try:
        payload = stc_live.query_events(
            conn,
            theater=(request.args.get("theater") or "").strip(),
            q=(request.args.get("q") or "").strip(),
            store=req_store,
            rule_id=(request.args.get("rule_id") or "").strip(),
            msg_id=(request.args.get("msg_id") or "").strip()[:120],
            room_id=req_room,
            start=g.date_range[0].isoformat(),
            end=g.date_range[1].isoformat(),
            limit=limit, offset=offset,
            status=(request.args.get("status") or "valid").strip(),
            allowed_stores=scope["names"] if scope is not None else None,
        )
    except ValueError:
        abort(400, description="日期格式应为 YYYY-MM-DD")
    finally:
        conn.close()
    return jsonify(mask_sensitive_obj(payload, skip_keys=("room_id", "msg_id", "rule_id")))


@app.route("/api/group/<room_id>/members")
def group_members_api(room_id):
    if not rbac.can_view_details():
        return jsonify({"error": "当前账号无权查看群成员"}), 403
    if not _ROOM_RE.match(room_id):
        abort(400)
    scope = _store_scope()
    if scope is not None:
        if scope["empty"] or not rbac.store_scope_allows_room(scope, room_id, db_path=_db_path()):
            return jsonify({"error": "无权查看其他门店的群成员"}), 403
    try:
        members = stc_live.group_members(ROOT, room_id)
        return jsonify({"members": mask_sensitive_obj(members, skip_keys=("userid",))})
    except Exception:
        logging.exception("拉取群成员失败")
        return jsonify({"error": "群成员暂时无法加载，请稍后重试"}), 502


@app.route("/api/timeout/context")
def timeout_context_api():
    if not rbac.can_view_details():
        return jsonify({"error": "当前账号无权查看聊天记录"}), 403
    room_id = (request.args.get("room_id") or "").strip()
    at = (request.args.get("at") or "").strip()
    if not _ROOM_RE.match(room_id) or not re.match(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$", at):
        abort(400)
    scope = _store_scope()
    if scope is not None:
        if scope["empty"] or not rbac.store_scope_allows_room(scope, room_id, db_path=_db_path()):
            return jsonify({"error": "无权查看其他门店的聊天记录"}), 403
    try:
        minutes = int(request.args.get("minutes") or 30)
    except ValueError:
        minutes = 30
    try:
        msg_id = (request.args.get("msg_id") or "").strip()[:120]
        payload = stc_live.chat_context(ROOT, room_id, at, min(max(minutes, 1), 240), msg_id=msg_id)
        return jsonify(mask_sensitive_obj(payload, skip_keys=("room_id", "msg_id", "userid")))
    except Exception:
        logging.exception("拉取会话上下文失败")
        return jsonify({"error": "聊天记录暂时无法加载，请稍后重试"}), 502


@app.route("/api/timeout/import", methods=["POST"])
@app.route("/api/timeout/import-scan", methods=["POST"])
def timeout_import_gone():
    return jsonify({"error": "该导入方式已停用，超时数据现由系统自动统计"}), 410


@app.route("/admin/rules")
def admin_rules_page():
    if not _can_view_admin_rules():
        abort(403)
    return render_template("admin_rules.html", nav_active="admin", can_edit_rules=_is_admin())


@app.route("/api/admin/rules")
def admin_rules_list():
    if not _can_view_admin_rules():
        abort(403)
    conn = timeout_algo.open_db(ROOT, db_path=_db_path())
    try:
        rules = timeout_algo.list_rules(conn)
        for grp in rules:
            for ver in [grp.get("current"), *(grp.get("history") or [])]:
                if isinstance(ver, dict) and ver.get("updated_by"):
                    ver["updated_by"] = _national_recipients_store.resolve_name(ver["updated_by"])
        from timeout_store import get_meta
        last = get_meta(conn, "last_run")
        days = conn.execute("SELECT MIN(day), MAX(day), COUNT(*) FROM chat_msg_day").fetchone()
    finally:
        conn.close()
    return jsonify({"rules": rules, "can_edit": _is_admin(), "job": timeout_algo.job_status(),
                    "last_run": json.loads(last) if last else None,
                    "archive": {"from": days[0], "to": days[1], "days": days[2]}})


def _start_recompute(start):
    started = timeout_algo.start_background(ROOT, start=start, fetch=False, label="规则变更重算")
    return started


@app.route("/api/admin/rules", methods=["POST"])
@app.route("/api/admin/rules/<rule_key>", methods=["POST"])
def admin_rules_save(rule_key=None):
    if not _is_admin():
        abort(403)
    data = request.get_json(silent=True) or {}
    conn = timeout_algo.open_db(ROOT, db_path=_db_path())
    try:
        key, since = timeout_algo.save_rule(conn, data, rule_key=rule_key, actor=_actor())
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except KeyError:
        return jsonify({"error": "规则不存在"}), 404
    finally:
        conn.close()
    started = _start_recompute(since)
    return jsonify({"rule_key": key, "recompute_from": since.isoformat(), "started": started,
                    "job": timeout_algo.job_status()})


@app.route("/api/admin/rules/<rule_key>", methods=["DELETE"])
def admin_rules_delete(rule_key):
    if not _is_admin():
        abort(403)
    conn = timeout_algo.open_db(ROOT, db_path=_db_path())
    try:
        since = timeout_algo.delete_rule(conn, rule_key)
    except KeyError:
        return jsonify({"error": "规则不存在"}), 404
    finally:
        conn.close()
    started = _start_recompute(since) if since is not None else False
    return jsonify({"deleted": rule_key, "recompute_from": since.isoformat() if since else "",
                    "started": started, "job": timeout_algo.job_status()})


@app.route("/api/admin/recompute", methods=["POST"])
def admin_recompute():
    if not _is_admin():
        abort(403)
    data = request.get_json(silent=True) or {}
    try:
        start = date.fromisoformat(str(data.get("start"))[:10]) if data.get("start") else None
    except ValueError:
        return jsonify({"error": "日期格式应为 YYYY-MM-DD"}), 400
    started = timeout_algo.start_background(ROOT, start=start, fetch=bool(data.get("fetch")), label="手动重算")
    return jsonify({"started": started, "job": timeout_algo.job_status()})


@app.route("/api/admin/job")
def admin_job():
    if not _can_view_admin_rules():
        abort(403)
    return jsonify(timeout_algo.job_status())


@app.route("/api/timeout/export")
def timeout_export_csv():
    if not rbac.can_view_exports():
        return jsonify({"error": "当前账号无权导出超时统计"}), 403
    scope_perm = _store_scope()
    if scope_perm is not None and scope_perm["empty"]:
        return jsonify({"error": "当前门店账号尚未绑定门店，无法导出"}), 403
    payload = query_chart(
        ROOT,
        scope=request.args.get("scope") or "national",
        ident=request.args.get("id") or "",
        grain=request.args.get("grain") or "month",
        start=g.date_range[0].isoformat(),
        end=g.date_range[1].isoformat(),
        theater=request.args.get("theater") or "",
        q=request.args.get("q") or "",
        rule_id=request.args.get("rule_id") or "",
        allowed_stores=scope_perm["names"] if scope_perm is not None else None,
        db_path=_db_path(),
    )
    rules = payload.get("totals", {}).get("rules") or []
    output = io.StringIO()
    writer = csv.writer(output)
    header = ["排名", "门店", "售后区域", "计入消息数", "触发群数", "规则触发次数"]
    for rule in rules:
        header.append((rule.get("rule_name") or rule.get("rule_id")) + "次数")
    writer.writerow(header)
    for idx, row in enumerate(payload.get("stores") or [], 1):
        line = [
            idx,
            mask_sensitive_text(row.get("store") or ""),
            row.get("theater") or "",
            row.get("messages") or 0,
            row.get("rooms") or 0,
            row.get("triggers") or 0,
        ]
        by_rule = row.get("by_rule") or {}
        for rule in rules:
            cell = by_rule.get(rule.get("rule_id")) or {}
            line.append(cell.get("triggers") or 0)
        writer.writerow(line)
    filename = "超时提醒门店统计.csv"
    return Response(
        output.getvalue().encode("utf-8-sig"),
        mimetype="text/csv; charset=utf-8-sig",
        headers={"Content-Disposition": "attachment; filename*=UTF-8''" + quote(filename)},
    )


# --- 群名关键字统计（基于 chat_store，只读查询） ---
def _keyword_payload():
    if not rbac.can_view_details():
        return None, (jsonify({"error": "当前账号无权查看客户群关键字明细"}), 403)
    keyword = request.args.get("keyword") or ""
    theater = (request.args.get("theater") or "").strip()
    store_q = (request.args.get("q") or "").strip()
    only_robot = (request.args.get("only_robot") or "0").strip().lower() in ("1", "true", "yes", "on")
    db_path = _db_path()
    scope = _store_scope()
    allowed = scope["names"] if scope is not None else None
    if not os.path.isfile(db_path):
        return None, (jsonify({"error": "暂无客户群数据，请等待系统同步完成"}), 400)
    conn = open_ro(db_path)
    try:
        payload = query_keyword_groups(
            conn,
            keyword,
            theater=theater,
            only_robot=only_robot,
            store_q=store_q,
            allowed_stores=allowed,
        )
    except KeywordError as exc:
        return None, (jsonify({"error": str(exc)}), 400)
    finally:
        conn.close()
    if not payload.get("synced_at"):
        data = load_data()
        if data and data.get("updated_at"):
            payload["synced_at"] = data["updated_at"]
    code_by_name = groups_client.canonical_store_codes_by_name()
    for row in payload.get("by_store") or []:
        st_name = str(row.get("store") or "").strip()
        row["store_code"] = (code_by_name.get(st_name) or groups_client.resolve_store_code(st_name)) if st_name else ""
    return payload, None


@app.route("/groups")
def groups_page():
    if not rbac.can_view_details():
        abort(403)
    scope = _store_scope()
    return render_template("groups.html", store_unbound=bool(scope is not None and scope["empty"]))


def _normalize_group_assign_fields(target_code_raw, status_raw):
    tc = str(target_code_raw or "").strip()
    status = str(status_raw or "assigned").strip() or "assigned"
    if tc == "__non_store__" or status == "non_store":
        return "", "non_store"
    if status == "pending" or not tc:
        return "", "pending"
    return tc, "assigned"


def _safe_group_assignments_next(raw_next: str | None) -> str:
    nxt = str(raw_next or "").strip()
    if nxt.startswith("/group-assignments") and not nxt.startswith("//"):
        return nxt
    return "/group-assignments"


@app.route("/group-assignments")
def group_assignments_page():
    if not rbac.can_view_details():
        abort(403)
    scope = _store_scope()
    if scope is not None and scope["empty"]:
        empty_data = {
            "total": 0,
            "page": 1,
            "size": 50,
            "rows": [],
            "summary": {"groups_total": 0, "groups_assigned": 0, "groups_pending": 0, "groups_non_store": 0},
            "stores": [],
            "regions": [],
        }
        return render_template(
            "group_assignments.html",
            nav_active="group_assignments",
            data=empty_data,
            summary=empty_data["summary"],
            active_stores=[],
            assignable_stores=[],
            standard_regions=[],
            status="",
            region="",
            store_code="",
            raw_store="",
            robot="all",
            q="",
            total_pages=1,
            qs_base="",
            can_edit=False,
            error_msg="",
            store_unbound=True,
        )

    status = (request.args.get("status") or "").strip()
    if status not in ("", "pending", "assigned", "non_store"):
        status = ""
    region = (request.args.get("region") or "").strip()
    store_code = (request.args.get("store_code") or "").strip()
    raw_store = (request.args.get("raw_store") or "").strip()
    robot = (request.args.get("robot") or "all").strip()
    if robot not in ("all", "1", "0"):
        robot = "all"
    q = (request.args.get("q") or "").strip()
    try:
        page = max(1, int(request.args.get("page") or 1))
    except ValueError:
        page = 1
    try:
        size = max(1, min(200, int(request.args.get("size") or 50)))
    except ValueError:
        size = 50

    if scope is not None:
        if store_code and store_code.upper() not in scope["codes"]:
            abort(403)
        if not store_code and len(scope["codes"]) == 1:
            store_code = next(iter(scope["codes"]))

    error_msg = ""
    try:
        if scope is not None and not store_code and len(scope["codes"]) > 1:
            merged_rows: list[dict] = []
            seen_rooms: set[str] = set()
            all_stores_meta: list[dict] = []
            for code_item in sorted(scope["codes"]):
                part = groups_client.fetch_group_assignments(
                    status="assigned",
                    region=region,
                    store_code=code_item,
                    raw_store=raw_store,
                    robot=robot,
                    q=q,
                    page=1,
                    size=200,
                )
                if not all_stores_meta:
                    all_stores_meta = list(part.get("stores") or [])
                for row in part.get("rows") or []:
                    rid = str(row.get("room_id") or "")
                    if rid and rid in seen_rooms:
                        continue
                    if str(row.get("target_code") or "").strip().upper() in scope["codes"]:
                        if rid:
                            seen_rooms.add(rid)
                        merged_rows.append(row)
            start_idx = (page - 1) * size
            data = {
                "total": len(merged_rows),
                "page": page,
                "size": size,
                "rows": merged_rows[start_idx : start_idx + size],
                "summary": {
                    "groups_total": len(merged_rows),
                    "groups_assigned": len(merged_rows),
                    "groups_pending": 0,
                    "groups_non_store": 0,
                },
                "stores": all_stores_meta,
                "regions": list(groups_client.STANDARD_REGIONS),
            }
        else:
            data = groups_client.fetch_group_assignments(
                status=status,
                region=region,
                store_code=store_code,
                raw_store=raw_store,
                robot=robot,
                q=q,
                page=page,
                size=size,
            )
    except groups_client.GroupsApiError as exc:
        error_msg = str(exc)
        snap = groups_client.load_snapshot()
        data = {
            "total": 0,
            "page": page,
            "size": size,
            "rows": [],
            "summary": {"groups_total": 0, "groups_assigned": 0, "groups_pending": 0, "groups_non_store": 0},
            "stores": [s for s in (snap.get("stores") or []) if isinstance(s, dict)],
            "regions": list(groups_client.STANDARD_REGIONS),
        }

    if scope is not None:
        filtered_rows = [
            row
            for row in (data.get("rows") or [])
            if str(row.get("target_code") or "").strip().upper() in scope["codes"]
        ]
        data["rows"] = filtered_rows
        data["total"] = len(filtered_rows) if len(scope["codes"]) > 1 else int(data.get("total") or len(filtered_rows))
        if len(filtered_rows) == 0 and data["total"] > 0 and not store_code:
            data["total"] = 0
        data["summary"] = {
            "groups_total": data["total"],
            "groups_assigned": data["total"],
            "groups_pending": 0,
            "groups_non_store": 0,
        }
        data["stores"] = [
            st
            for st in (data.get("stores") or [])
            if isinstance(st, dict) and str(st.get("code") or "").strip().upper() in scope["codes"]
        ]
        data["regions"] = sorted(
            {str(st.get("region") or "").strip() for st in data["stores"] if str(st.get("region") or "").strip()}
        )

    if data.get("rows"):
        groups_client.enrich_group_rows_entities(data["rows"], host_header=_request_host_header())

    can_edit = _can_edit_group_assignments()
    is_sup = rbac.is_supervisor()
    if can_edit and is_sup:
        sup_regions = set(rbac.supervisor_regions())
        assignable_stores = [
            st
            for st in (data.get("stores") or [])
            if isinstance(st, dict) and rbac._norm_region(st.get("region")) in sup_regions
        ]
        for row in data.get("rows") or []:
            tc = str(row.get("target_code") or "").strip()
            tr = rbac._norm_region(row.get("target_region") or "")
            if tc:
                if tr:
                    row["row_can_edit"] = tr in sup_regions
                else:
                    row["row_can_edit"] = rbac.supervisor_can_write_store(tc)
            else:
                row["row_can_edit"] = bool(sup_regions)
    else:
        assignable_stores = list(data.get("stores") or []) if can_edit else []
        for row in data.get("rows") or []:
            row["row_can_edit"] = bool(can_edit)

    total = int(data.get("total") or 0)
    eff_size = max(1, int(data.get("size") or size))
    total_pages = max(1, (total + eff_size - 1) // eff_size)
    qs_pairs = []
    if status:
        qs_pairs.append(("status", status))
    if region:
        qs_pairs.append(("region", region))
    if store_code:
        qs_pairs.append(("store_code", store_code))
    if raw_store:
        qs_pairs.append(("raw_store", raw_store))
    if robot != "all":
        qs_pairs.append(("robot", robot))
    if q:
        qs_pairs.append(("q", q))
    qs_base = urlencode(qs_pairs)

    return render_template(
        "group_assignments.html",
        nav_active="group_assignments",
        data=data,
        summary=data["summary"],
        active_stores=data["stores"],
        assignable_stores=assignable_stores,
        standard_regions=data["regions"],
        status=status,
        region=region,
        store_code=store_code,
        raw_store=raw_store,
        robot=robot,
        q=q,
        total_pages=total_pages,
        qs_base=qs_base,
        can_edit=can_edit,
        error_msg=error_msg,
        store_unbound=False,
    )


@app.post("/group-assignments/assign")
@app.post("/api/group-assignments/assign")
def group_assignments_assign():
    want_json = request.path.startswith("/api/") or request.is_json
    if not _can_edit_group_assignments():
        if want_json:
            return jsonify({"ok": False, "error": "当前账号无权调整客户群归属"}), 403
        abort(403)
    if request.is_json:
        body = request.get_json(silent=True) or {}
        room_id = str(body.get("room_id") or "").strip()
        target_code, status = _normalize_group_assign_fields(body.get("target_code"), body.get("status"))
        note = str(body.get("note") or "").strip()[:200]
        next_url = _safe_group_assignments_next(body.get("next"))
    else:
        room_id = (request.form.get("room_id") or "").strip()
        target_code, status = _normalize_group_assign_fields(
            request.form.get("target_code"), request.form.get("status")
        )
        note = (request.form.get("note") or "").strip()[:200]
        next_url = _safe_group_assignments_next(request.form.get("next"))

    if not room_id:
        if want_json:
            return jsonify({"ok": False, "error": "缺少客户群标识"}), 400
        return redirect(next_url, code=303)

    ok_scope, scope_err = rbac.check_supervisor_group_write(
        [room_id],
        target_code=target_code,
        status=status,
        db_path=_db_path(),
    )
    if not ok_scope:
        if want_json:
            return jsonify({"ok": False, "error": scope_err}), 403
        abort(403)

    try:
        res = groups_client.assign_group_remote(
            room_id,
            target_code=target_code,
            status=status,
            note=note,
            actor=_actor(),
            actor_role=_actor_role(),
        )
    except groups_client.GroupsApiError as exc:
        if want_json:
            return jsonify({"ok": False, "error": str(exc)}), exc.status_code
        return redirect(next_url, code=303)

    try:
        maybe_refresh_from_groups_export(min_interval=0.0, async_run=False, force=True)
    except Exception:
        logging.exception("客户群归属变更后同步本地库失败")

    if want_json:
        return jsonify({"ok": True, "group": res.get("group")})
    return redirect(next_url, code=303)


@app.post("/group-assignments/batch-assign")
@app.post("/api/group-assignments/batch-assign")
def group_assignments_batch_assign():
    want_json = request.path.startswith("/api/") or request.is_json
    if not _can_edit_group_assignments():
        if want_json:
            return jsonify({"ok": False, "error": "当前账号无权批量调整客户群归属"}), 403
        abort(403)
    if request.is_json:
        body = request.get_json(silent=True) or {}
        raw_ids = body.get("room_ids") or []
        room_ids = [str(x or "").strip() for x in (raw_ids if isinstance(raw_ids, list) else []) if str(x or "").strip()]
        target_code, status = _normalize_group_assign_fields(body.get("target_code"), body.get("status"))
        note = str(body.get("note") or "").strip()[:200]
        next_url = _safe_group_assignments_next(body.get("next"))
    else:
        room_ids = [str(x or "").strip() for x in request.form.getlist("room_ids") if str(x or "").strip()]
        target_code, status = _normalize_group_assign_fields(
            request.form.get("target_code"), request.form.get("status")
        )
        note = (request.form.get("note") or "").strip()[:200]
        next_url = _safe_group_assignments_next(request.form.get("next"))

    if not room_ids:
        if want_json:
            return jsonify({"ok": False, "error": "请先选择至少一个客户群"}), 400
        return redirect(next_url, code=303)

    ok_scope, scope_err = rbac.check_supervisor_group_write(
        room_ids,
        target_code=target_code,
        status=status,
        db_path=_db_path(),
    )
    if not ok_scope:
        if want_json:
            return jsonify({"ok": False, "error": scope_err}), 403
        abort(403)

    try:
        res = groups_client.batch_assign_groups_remote(
            room_ids,
            target_code=target_code,
            status=status,
            note=note,
            actor=_actor(),
            actor_role=_actor_role(),
        )
    except groups_client.GroupsApiError as exc:
        if want_json:
            return jsonify({"ok": False, "error": str(exc)}), exc.status_code
        return redirect(next_url, code=303)

    try:
        maybe_refresh_from_groups_export(min_interval=0.0, async_run=False, force=True)
    except Exception:
        logging.exception("客户群批量归属变更后同步本地库失败")

    if want_json:
        return jsonify({"ok": True, "updated": int(res.get("updated") or len(room_ids))})
    return redirect(next_url, code=303)


@app.post("/api/group-assignments/import-order-links")
def group_assignments_import_order_links():
    if not _can_edit_group_assignments():
        return jsonify({"ok": False, "error": "当前账号无权导入订单群关联数据"}), 403
    upload = request.files.get("file")
    if upload is None or not (upload.filename or "").strip():
        return jsonify({"ok": False, "error": "请选择需要导入的 Excel 或 CSV 文件"}), 400
    orig_name = os.path.basename(upload.filename.strip())
    ext = os.path.splitext(orig_name)[1].lower()
    if ext not in (".xlsx", ".xlsm", ".csv"):
        return jsonify({"ok": False, "error": "仅支持上传 Excel（.xlsx）或 CSV（.csv）文件"}), 400
    content = upload.read()
    if not content:
        return jsonify({"ok": False, "error": "上传文件为空"}), 400
    try:
        res = groups_client.import_order_group_links_remote(
            orig_name,
            content,
            actor=_actor(),
            actor_role=_actor_role(),
        )
    except groups_client.GroupsApiError as exc:
        return jsonify({"ok": False, "error": str(exc)}), exc.status_code

    try:
        maybe_refresh_from_groups_export(min_interval=0.0, async_run=False, force=True)
    except Exception:
        logging.exception("订单群关联导入后同步本地库失败")

    return jsonify({"ok": True, "result": res.get("result") or res})


def _group_list_payload(*, paginate=True):
    if not rbac.can_view_details():
        abort(403)
    page, size = 1, None
    if paginate:
        page_raw = request.args.get("page", "1")
        size_raw = request.args.get("size", "50")
        try:
            page = int(page_raw if page_raw not in ("", None) else 1)
            size = int(size_raw if size_raw not in ("", None) else 50)
        except (TypeError, ValueError):
            abort(400, description="page/size 必须是正整数")
        if page < 1 or size < 1:
            abort(400, description="page/size 必须是正整数")
        size = min(size, 100)
    robot = (request.args.get("robot") or "all").strip().lower()
    if robot not in ("all", "1", "0"):
        abort(400, description="robot 只能是 all、1 或 0")

    scope = _store_scope()
    allowed = scope["names"] if scope is not None else None
    db_path = _db_path()
    if not os.path.isfile(db_path):
        return {"total": 0, "page": page, "size": size, "rows": [], "theaters": []}
    conn = open_ro(db_path)
    try:
        payload = query_group_list(
            conn,
            q=request.args.get("q") or "",
            theater=request.args.get("theater") or "",
            store=request.args.get("store") or "",
            robot=robot,
            page=page,
            size=size,
            allowed_stores=allowed,
        )
    except GroupListError as exc:
        abort(400, description=str(exc))
    finally:
        conn.close()
    if paginate and payload.get("rows"):
        entities_map = groups_client.load_groups_entities_map(
            [r.get("room_id") or "" for r in payload["rows"]],
            host_header=_request_host_header(),
        )
        code_by_name = groups_client.canonical_store_codes_by_name()
        for row in payload["rows"]:
            ent = entities_map.get(str(row.get("room_id") or "").strip()) or {"owners": [], "vehicles": []}
            row["linked_owners"] = ent["owners"]
            row["linked_vehicles"] = ent["vehicles"]
            st_name = str(row.get("store") or "").strip()
            row["store_code"] = (code_by_name.get(st_name) or groups_client.resolve_store_code(st_name)) if st_name else ""
    return payload


@app.route("/api/groups/list")
def api_groups_list():
    return jsonify(_group_list_payload())


@app.route("/api/groups/list/export")
def api_groups_list_export():
    if not rbac.can_view_exports():
        return jsonify({"error": "当前账号无权导出客户群列表"}), 403
    scope = _store_scope()
    if scope is not None and scope["empty"]:
        return jsonify({"error": "当前门店账号尚未绑定门店，无法导出"}), 403
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.utils import get_column_letter

    payload = _group_list_payload(paginate=False)
    # 全量行只查询一次；写入式工作簿避免再将所有 Excel 单元格保存在内存中。
    wb = Workbook(write_only=True)
    ws = wb.create_sheet("群列表")
    ws.freeze_panes = "A2"
    for idx, width in enumerate([60, 38, 34, 18, 20, 18, 10, 30], 1):
        ws.column_dimensions[get_column_letter(idx)].width = width
    ws.append(["群名称", "群 ID", "店名", "售后区域", "是否拉了机器人", "群主", "群人数", "创建时间"])
    for row in payload["rows"]:
        values = [
            row["group_name"], row["room_id"], row["store"], row["theater"],
            "是" if row["in_robot"] else "否",
            row["owner_name"], row["member_count"], row["create_time"],
        ]
        cells = []
        for value in values:
            cell = WriteOnlyCell(ws, value=value)
            if isinstance(value, str):
                # 群名等外部文本按原文导出，不能被 Excel 当作公式执行。
                cell.data_type = "s"
            cells.append(cell)
        ws.append(cells)
    ws.auto_filter.ref = f"A1:H{len(payload['rows']) + 1}"

    buf = io.BytesIO()
    wb.save(buf)
    filename = f"群列表_{datetime.now(SHANGHAI):%Y%m%d}.xlsx"
    return Response(
        buf.getvalue(),
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename*=UTF-8''" + quote(filename)},
    )


@app.route("/api/groups/keyword")
def api_groups_keyword():
    payload, err = _keyword_payload()
    if err:
        return err
    return jsonify(payload)


@app.route("/api/groups/keyword/export")
def api_groups_keyword_export():
    if not rbac.can_view_exports():
        return jsonify({"error": "当前账号无权导出关键字统计"}), 403
    scope = _store_scope()
    if scope is not None and scope["empty"]:
        return jsonify({"error": "当前门店账号尚未绑定门店，无法导出"}), 403
    from openpyxl import Workbook
    from openpyxl.utils import get_column_letter

    payload, err = _keyword_payload()
    if err:
        return err

    wb = Workbook()

    def sheet_rows(title, header, rows, widths=None):
        ws = wb.create_sheet(title)
        ws.append(header)
        for row in rows:
            ws.append(row)
        if widths:
            for idx, width in enumerate(widths, 1):
                ws.column_dimensions[get_column_letter(idx)].width = width
        return ws

    ws = wb.active
    ws.title = "汇总"
    summary_rows = [
        ("关键字", payload["keyword"]),
        ("售后区域筛选", payload.get("theater") or "全部"),
        ("门店筛选", payload.get("q") or "全部"),
        ("仅已拉机器人群", "是" if payload.get("only_robot") else "否"),
        ("匹配群总数", payload["total"]),
        ("已拉机器人群数", payload["robot_total"]),
        ("涉及门店数", payload["matched_store_total"]),
        ("未归店群数", payload["unmatched_total"]),
        ("数据同步时间", payload.get("synced_at") or ""),
    ]
    for row in summary_rows:
        ws.append(row)
    ws.column_dimensions["A"].width = 16
    ws.column_dimensions["B"].width = 44

    sheet_rows(
        "按售后区域",
        ["售后区域", "群数", "门店数"],
        [(r["theater"], r["group_count"], r["store_count"]) for r in payload["by_theater"]],
        widths=[20, 10, 10],
    )
    sheet_rows(
        "按门店",
        ["排名", "门店", "售后区域", "群数", "已拉机器人"],
        [
            (idx, r["store"], r["theater"], r["group_count"], r["robot_count"])
            for idx, r in enumerate(payload["by_store"], 1)
        ],
        widths=[8, 34, 16, 10, 14],
    )
    sheet_rows(
        "未归店群",
        ["序号", "群名", "是否已拉机器人"],
        [(idx, r["group_name"], "是" if r["in_robot"] else "否") for idx, r in enumerate(payload["unmatched"], 1)],
        widths=[8, 60, 16],
    )
    sheet_rows(
        "群明细",
        ["序号", "群名", "门店", "售后区域", "是否已拉机器人"],
        [
            (idx, r["group_name"], r["store"], r["theater"], "是" if r["in_robot"] else "否")
            for idx, r in enumerate(payload["groups"], 1)
        ],
        widths=[8, 60, 34, 16, 16],
    )

    buf = io.BytesIO()
    wb.save(buf)
    safe_kw = re.sub(r'[\\/:*?"<>|\r\n]+', "_", payload["keyword"])[:60] or "空"
    filename = f"群名统计_{safe_kw}.xlsx"
    return Response(
        buf.getvalue(),
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename*=UTF-8''" + quote(filename)},
    )
register_score(app, ROOT)

# --- HeroClaw 统一通知管理（/notifications） ---
try:
    from pathlib import Path as _HcPath
    from mhero_auth.heroclaw import NotifyConfigStore as _HcNotifyStore
    from mhero_auth.notify_ui import register_flask_notify_routes as _hc_register_routes

    _cleaner_notify_store = _HcNotifyStore(
        "cleaner",
        _HcPath(os.environ.get("CLEANER_NOTIFY_RULES_FILE") or os.path.join(ROOT, "data", "heroclaw_notify_rules.json")),
    )

    def _can_edit_cleaner_notify() -> bool:
        s = getattr(g, "mhero_session", None)
        if s is not None:
            return getattr(s, "role", "") == "admin" or bool(getattr(s, "ga", False))
        mode = os.environ.get("MHERO_AUTH_CLEANER", os.environ.get("MHERO_AUTH", "off")).strip().lower()
        return mode in ("", "0", "off", "false")

    _hc_register_routes(
        app,
        _cleaner_notify_store,
        render_page=lambda panel_html: render_template(
            "notifications.html",
            notify_panel_html=panel_html,
            nav_active="notifications",
        ),
        can_edit_fn=lambda: _can_edit_cleaner_notify(),
        actor_fn=lambda: _actor(),
        extra_top_html_fn=lambda: render_national_recipients_panel(
            _national_recipients_store,
            can_edit=_can_edit_cleaner_notify(),
        ),
    )
except Exception:
    logging.exception("初始化通知管理模块失败")
    _cleaner_notify_store = None


@app.get("/api/national-recipients")
def api_national_recipients_list():
    can_edit = _can_edit_cleaner_notify() if "_can_edit_cleaner_notify" in globals() else _is_admin()
    if not (can_edit or rbac.can_view_config()):
        return jsonify({"ok": False, "error": "当前账号无权查看全国收件人配置"}), 403
    return jsonify({
        "ok": True,
        "can_edit": can_edit,
        "items": _national_recipients_store.list_public(),
        "staff_options": _national_recipients_store.list_staff_options() if can_edit else [],
    })


@app.post("/api/national-recipients")
def api_national_recipients_save():
    can_edit = _can_edit_cleaner_notify() if "_can_edit_cleaner_notify" in globals() else _is_admin()
    if not can_edit:
        return jsonify({"ok": False, "error": "当前账号无权修改全国收件人"}), 403
    payload = request.get_json(silent=True) or {}
    try:
        item = _national_recipients_store.upsert(payload, actor=_actor())
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except KeyError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 404
    return jsonify({"ok": True, "item": item, "items": _national_recipients_store.list_public()})


@app.post("/api/national-recipients/<rid>/toggle")
def api_national_recipients_toggle(rid):
    can_edit = _can_edit_cleaner_notify() if "_can_edit_cleaner_notify" in globals() else _is_admin()
    if not can_edit:
        return jsonify({"ok": False, "error": "当前账号无权修改全国收件人"}), 403
    payload = request.get_json(silent=True)
    enabled = bool(payload["enabled"]) if isinstance(payload, dict) and "enabled" in payload else None
    try:
        item = _national_recipients_store.toggle(rid, enabled=enabled, actor=_actor())
    except KeyError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 404
    return jsonify({"ok": True, "item": item, "items": _national_recipients_store.list_public()})


@app.route("/api/national-recipients/<rid>", methods=["DELETE"])
@app.post("/api/national-recipients/<rid>/delete")
def api_national_recipients_delete(rid):
    can_edit = _can_edit_cleaner_notify() if "_can_edit_cleaner_notify" in globals() else _is_admin()
    if not can_edit:
        return jsonify({"ok": False, "error": "当前账号无权修改全国收件人"}), 403
    ok = _national_recipients_store.delete(rid, actor=_actor())
    if not ok:
        return jsonify({"ok": False, "error": "未找到对应的全国收件人"}), 404
    return jsonify({"ok": True, "items": _national_recipients_store.list_public()})


if not os.environ.get("PYTEST_CURRENT_TEST"):
    start_groups_watcher(interval_seconds=3.0)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="企业微信管理控制台")
    parser.add_argument("--port", type=int, default=5001, help="监听端口（默认 5001）")
    args = parser.parse_args()
    app.run(host="0.0.0.0", port=args.port, debug=True)
