"""五级用户群体（admin / readonly_admin / supervisor / store / user）权限与行级数据隔离助手。

与 mhero_auth Stage 1 Session API（role / regions / store_codes / store_names / can_write_* / can_read_store）
保持一致，并兼顾未开启认证（auth-off）或独立 Flask 单测（g.mhero_session is None）场景。
"""

from __future__ import annotations

import fnmatch
import os
import sqlite3
from typing import Any, Iterable

from flask import g, request

import groups_client

SUPERVISOR_WRITE_PATHS: list[str] = [
    "/group-assignments/assign",
    "/group-assignments/batch-assign",
    "/api/group-assignments/assign",
    "/api/group-assignments/batch-assign",
    "/api/group-assignments/import-order-links",
]

ADMIN_PATHS: list[str] = [
    "/admin/*",
    "/api/admin/*",
    "/notifications",
    "/notifications/*",
    "/api/notifications/*",
    "/api/national-recipients",
    "/api/national-recipients/*",
]

USER_GET_PATHS: list[str] = [
    "/",
    "/theater/*",
    "/region/*",
    "/timeout",
    "/api/timeout/meta",
    "/api/timeout/chart",
    "/score",
    "/api/score/llm-status",
    "/api/segments",
    "/static/*",
    "/favicon.ico",
]

STORE_FORBIDDEN_PATHS: list[str] = [
    *ADMIN_PATHS,
    "/weekly-reports",
    "/weekly-reports/*",
]

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def match_paths(path: str, patterns: Iterable[str]) -> bool:
    return any(fnmatch.fnmatchcase(path, p) for p in patterns)


def wants_json() -> bool:
    accept = (request.headers.get("Accept") or "").lower()
    first = accept.split(",", 1)[0]
    if "text/html" in first:
        return False
    return (
        request.path.startswith("/api/")
        or "application/json" in accept
        or (request.headers.get("X-Requested-With") or "").lower() == "xmlhttprequest"
    )


def auth_mode_is_off() -> bool:
    mode = os.environ.get("MHERO_AUTH_CLEANER", os.environ.get("MHERO_AUTH", "off")).strip().lower()
    return mode in ("", "0", "off", "false")


def current_session():
    return getattr(g, "mhero_session", None)


def current_role(session=None) -> str:
    s = current_session() if session is None else session
    if s is None:
        return ""
    if bool(getattr(s, "ga", False)):
        return "admin"
    role = str(getattr(s, "role", "") or "user").strip().lower()
    return role or "user"


def is_admin(session=None) -> bool:
    s = current_session() if session is None else session
    if s is None:
        return False
    return current_role(s) == "admin"


def is_readonly_admin(session=None) -> bool:
    s = current_session() if session is None else session
    if s is None:
        return False
    return current_role(s) == "readonly_admin"


def is_supervisor(session=None) -> bool:
    s = current_session() if session is None else session
    if s is None:
        return False
    return current_role(s) == "supervisor"


def is_store(session=None) -> bool:
    s = current_session() if session is None else session
    if s is None:
        return False
    return current_role(s) == "store"


def is_user(session=None) -> bool:
    s = current_session() if session is None else session
    if s is None:
        return False
    return current_role(s) == "user"


def can_view_config(session=None) -> bool:
    """查看统计规则与通知管理（admin / readonly_admin；未开认证的独立测试沿用放行）。"""
    s = current_session() if session is None else session
    if s is None:
        return auth_mode_is_off()
    return current_role(s) in ("admin", "readonly_admin")


def can_write_global(session=None) -> bool:
    """修改全局规则、通知配置、全国收件人、触发重算/智能复核（仅 admin）。"""
    s = current_session() if session is None else session
    if s is None:
        return auth_mode_is_off()
    return current_role(s) == "admin"


def can_view_details(session=None) -> bool:
    """下钻查看门店详情、客户群列表/明细、超时消息明细与导出（user 禁止）。"""
    s = current_session() if session is None else session
    if s is None:
        return True
    return current_role(s) in ("admin", "readonly_admin", "supervisor", "store")


def can_view_exports(session=None) -> bool:
    return can_view_details(session)


def can_view_weekly_reports(session=None) -> bool:
    """查看/下载全量周报 Excel（含全国各店汇总，store 与 user 禁止）。"""
    s = current_session() if session is None else session
    if s is None:
        return False
    return current_role(s) in ("admin", "readonly_admin", "supervisor")


def can_edit_group_assignments(session=None) -> bool:
    """修改客户群归属（admin 全局可写；supervisor 仅本区域可写；其余只读/禁写）。"""
    s = current_session() if session is None else session
    if s is None:
        return auth_mode_is_off()
    return current_role(s) in ("admin", "supervisor")


def _norm_region(raw: str | None) -> str:
    try:
        from mhero_auth.policy import normalize_region as _auth_norm_region

        v = _auth_norm_region(raw)
        if v:
            return v
    except Exception:
        pass
    return groups_client.normalize_region(raw)


def supervisor_regions(session=None) -> tuple[str, ...]:
    s = current_session() if session is None else session
    if s is None:
        return ()
    raw = getattr(s, "regions", ()) or ()
    out: list[str] = []
    for item in raw:
        nr = _norm_region(item)
        if nr and nr not in out:
            out.append(nr)
    return tuple(out)


def supervisor_can_write_region(region: str | None, session=None) -> bool:
    s = current_session() if session is None else session
    if s is None:
        return auth_mode_is_off()
    role = current_role(s)
    if role == "admin":
        return True
    if role != "supervisor":
        return False
    nr = _norm_region(region)
    if not nr:
        return False
    fn = getattr(s, "can_write_region", None)
    if callable(fn):
        try:
            if fn(nr):
                return True
        except Exception:
            pass
    return nr in supervisor_regions(s)


def supervisor_can_write_store(store_code_or_name: str | None, session=None) -> bool:
    """校验督导是否有权向目标门店写入（支持本地快照/库/mhero_auth 三路解析，fail-closed）。"""
    s = current_session() if session is None else session
    if s is None:
        return auth_mode_is_off()
    role = current_role(s)
    if role == "admin":
        return True
    if role != "supervisor":
        return False
    raw = str(store_code_or_name or "").strip()
    if not raw or not supervisor_regions(s):
        return False

    # 1) 优先用 groups_client 本地目录解析门店所属售后区域
    resolved_region = ""
    res = groups_client.resolve_store(raw)
    if res and res.get("status") == "mapped" and res.get("region"):
        resolved_region = str(res["region"]).strip()
    if not resolved_region:
        detail = groups_client.lookup_store_detail(raw)
        if detail and detail.get("found") and detail.get("region"):
            resolved_region = str(detail["region"]).strip()
    if resolved_region:
        return supervisor_can_write_region(resolved_region, s)

    # 2) 回退调用 mhero_auth Session.can_write_store
    fn = getattr(s, "can_write_store", None)
    if callable(fn):
        try:
            return bool(fn(raw))
        except Exception:
            return False
    return False


def lookup_group_current_region(room_id: str, *, db_path: str | None = None) -> tuple[str, str]:
    """查询客户群当前归属的 (target_code_or_store, region)。未归属返回 ('', '')。"""
    rid = str(room_id or "").strip()
    if not rid:
        return "", ""

    # 1) 本地 m-hero-groups 快照 / SQLite
    local = groups_client.lookup_group_assignment_local(rid)
    if local is not None:
        status = str(local.get("status") or "").strip().lower()
        tc = str(local.get("target_code") or "").strip().upper()
        tr = _norm_region(local.get("target_region") or "")
        if status == "assigned" and (tc or tr):
            if not tr and tc:
                detail = groups_client.lookup_store_detail(tc)
                tr = _norm_region(detail.get("region") if detail else "")
            return tc, tr
        return "", ""

    # 2) 本地 timeout.db chat_store
    if db_path and os.path.isfile(db_path):
        conn: sqlite3.Connection | None = None
        try:
            from group_keyword import open_ro

            conn = open_ro(db_path)
            row = conn.execute(
                "SELECT store, theater FROM chat_store WHERE room_id = ? LIMIT 1",
                (rid,),
            ).fetchone()
            if row is not None:
                st = str(row["store"] or "").strip()
                th = str(row["theater"] or "").strip()
                if st:
                    res = groups_client.resolve_store(st)
                    reg = _norm_region((res.get("region") if res else "") or th)
                    code = str((res.get("code") if res else "") or st).strip()
                    return code, reg
        except sqlite3.Error:
            pass
        finally:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass

    return "", ""


def check_supervisor_group_write(
    room_ids: Iterable[str],
    *,
    target_code: str,
    status: str,
    db_path: str | None = None,
    session=None,
) -> tuple[bool, str]:
    """督导写客户群归属时的完整区域边界校验：
    1) 督导必须具备有效所辖区域；
    2) 若目标状态为 assigned，目标门店必须属于督导所辖区域；
    3) 待改派的每个客户群，若当前已归属在非本区门店名下，严禁跨区改派或移出。
    """
    s = current_session() if session is None else session
    role = current_role(s)
    if s is None or role == "admin":
        return True, ""
    if role != "supervisor":
        return False, "当前账号无权调整客户群归属"
    if not supervisor_regions(s):
        return False, "当前督导账号尚未绑定售后区域，无权调整客户群归属"

    if status == "assigned":
        if not target_code or not supervisor_can_write_store(target_code, s):
            return False, "督导仅可将客户群指派至所辖售后区域内的门店"

    for rid in room_ids:
        cur_target, cur_region = lookup_group_current_region(rid, db_path=db_path)
        if cur_target and cur_region and not supervisor_can_write_region(cur_region, s):
            return False, "该客户群当前归属其他售后区域，督导不可跨区改派"
        if cur_target and not cur_region and not supervisor_can_write_store(cur_target, s):
            return False, "该客户群当前归属门店不在所辖售后区域内，督导不可跨区改派"

    return True, ""


def resolve_store_scope(session=None, *, db_path: str | None = None) -> dict[str, Any] | None:
    """门店角色（role='store'）返回严格绑定门店作用域；非门店角色返回 None（无行级门店限制）。

    返回结构：
    {
        "codes": set[str],     # 绑定标准门店编码（大写）
        "names": set[str],     # 解析出的对应门店名集合（含本地库与目录映射）
        "theaters": set[str],  # 绑定门店所属售后区域/战区集合
        "empty": bool,         # True 表示未绑定任何门店（严禁回退全量）
    }
    """
    s = current_session() if session is None else session
    if s is None or current_role(s) != "store":
        return None

    codes = {
        str(c).strip().upper()
        for c in (getattr(s, "store_codes", ()) or ())
        if str(c).strip()
    }
    if not codes:
        return {"codes": set(), "names": set(), "theaters": set(), "empty": True}

    names: set[str] = {
        str(n).strip()
        for n in (getattr(s, "store_names", ()) or ())
        if str(n).strip()
    }
    theaters: set[str] = set()

    # 1) mhero_auth.policy.resolve_store_names
    try:
        from mhero_auth.policy import resolve_store_names as _auth_resolve_names

        for nm in _auth_resolve_names(tuple(sorted(codes))):
            if str(nm or "").strip():
                names.add(str(nm).strip())
    except Exception:
        pass

    # 2) groups_client 门店主目录
    code_by_name = groups_client.canonical_store_codes_by_name()
    for nm, cd in code_by_name.items():
        if str(cd or "").strip().upper() in codes and nm:
            names.add(nm)
    for cd in sorted(codes):
        detail = groups_client.lookup_store_detail(cd)
        if detail and detail.get("found"):
            if detail.get("name"):
                names.add(str(detail["name"]).strip())
            if detail.get("legacy_name"):
                names.add(str(detail["legacy_name"]).strip())
            if detail.get("region"):
                theaters.add(str(detail["region"]).strip())

    # 3) 本地 timeout.db 中的店名与战区映射（兼容旧战区名如「华中战区」）
    if db_path and os.path.isfile(db_path):
        conn: sqlite3.Connection | None = None
        try:
            from group_keyword import open_ro

            conn = open_ro(db_path)
            for table in ("chat_store", "timeout_event"):
                exists = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                    (table,),
                ).fetchone()
                if not exists:
                    continue
                for row in conn.execute(
                    f"SELECT DISTINCT TRIM(IFNULL(store, '')) AS store, TRIM(IFNULL(theater, '')) AS theater FROM {table}"
                ):
                    st = row["store"]
                    th = row["theater"]
                    if not st:
                        continue
                    matched = st in names or st.upper() in codes
                    if not matched:
                        rc = code_by_name.get(st) or groups_client.resolve_store_code(st)
                        if rc and rc.upper() in codes:
                            matched = True
                    if matched:
                        names.add(st)
                        if th:
                            theaters.add(th)
        except sqlite3.Error:
            pass
        finally:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass

    return {
        "codes": codes,
        "names": names,
        "theaters": theaters,
        "empty": False,
    }


def store_scope_allows_store(
    scope: dict[str, Any] | None,
    *,
    store_code: str = "",
    store_name: str = "",
    session=None,
) -> bool:
    if scope is None:
        return True
    if scope["empty"]:
        return False
    code_u = str(store_code or "").strip().upper()
    name_s = str(store_name or "").strip()
    if code_u and code_u in scope["codes"]:
        return True
    if name_s and name_s in scope["names"]:
        return True
    if name_s:
        resolved = groups_client.resolve_store_code(name_s)
        if resolved and resolved.upper() in scope["codes"]:
            return True
    s = current_session() if session is None else session
    fn = getattr(s, "can_read_store", None) if s is not None else None
    if callable(fn):
        for candidate in (code_u, name_s):
            if candidate:
                try:
                    if fn(candidate):
                        return True
                except Exception:
                    pass
    return False


def store_scope_allows_room(
    scope: dict[str, Any] | None,
    room_id: str,
    *,
    db_path: str | None = None,
    session=None,
) -> bool:
    if scope is None:
        return True
    if scope["empty"]:
        return False
    rid = str(room_id or "").strip()
    if not rid:
        return False

    # 1) 本地 timeout.db chat_store / timeout_event
    if db_path and os.path.isfile(db_path):
        conn: sqlite3.Connection | None = None
        try:
            from group_keyword import open_ro

            conn = open_ro(db_path)
            row = conn.execute(
                "SELECT TRIM(IFNULL(store, '')) AS store FROM chat_store WHERE room_id = ? LIMIT 1",
                (rid,),
            ).fetchone()
            if row is not None and row["store"]:
                return store_scope_allows_store(scope, store_name=row["store"], session=session)
            ev_row = conn.execute(
                "SELECT TRIM(IFNULL(store, '')) AS store FROM timeout_event "
                "WHERE room_id = ? AND TRIM(IFNULL(store, '')) != '' ORDER BY created_at DESC LIMIT 1",
                (rid,),
            ).fetchone()
            if ev_row is not None and ev_row["store"]:
                return store_scope_allows_store(scope, store_name=ev_row["store"], session=session)
        except sqlite3.Error:
            pass
        finally:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass

    # 2) groups_client 本地归属映射
    local = groups_client.lookup_group_assignment_local(rid)
    if local and str(local.get("status") or "").strip().lower() == "assigned":
        tc = str(local.get("target_code") or "").strip().upper()
        if tc:
            return store_scope_allows_store(scope, store_code=tc, session=session)

    return False


def forbidden_message_for_role(role: str, method: str) -> str:
    if role == "readonly_admin" and method not in SAFE_METHODS:
        return "只读管理员仅可查看，不能执行修改操作"
    if role == "store":
        if method not in SAFE_METHODS:
            return "门店账号仅可查看绑定门店数据，不能执行修改操作"
        return "门店账号无权访问该配置或跨门店数据"
    if role == "user":
        return "普通用户仅可查看汇总统计，无权查看明细或导出"
    if role == "supervisor":
        return "督导账号无权访问全局规则与通知配置"
    return "权限不足"
