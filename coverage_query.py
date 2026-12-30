"""拉群覆盖页门店明细。全量群数 / 已拉机器人群数来自 chat_store。"""

from __future__ import annotations

import os
import sqlite3
from typing import Any
from urllib.parse import quote, urlencode

from group_keyword import list_theaters, open_ro
import groups_client
from list_filters import row_visible
from privacy_mask import mask_sensitive_text


def load_directory(db_path: str) -> list[dict[str, Any]]:
    """按门店汇总 chat_store：group_count 为群数，robot_group_count 为 in_robot 合计。"""
    if not db_path or not os.path.isfile(db_path):
        return []
    try:
        conn = open_ro(db_path)
    except sqlite3.Error:
        return []
    try:
        stats: dict[str, dict[str, Any]] = {}
        for row in conn.execute("SELECT store, theater, in_robot FROM chat_store"):
            name = (row["store"] or "").strip()
            if not name:
                continue
            item = stats.setdefault(
                name,
                {
                    "name": name,
                    "code": "",
                    "group_count": 0,
                    "robot_group_count": 0,
                    "theaters": {},
                },
            )
            item["group_count"] += 1
            if row["in_robot"]:
                item["robot_group_count"] += 1
            theater = (row["theater"] or "").strip()
            if theater:
                item["theaters"][theater] = item["theaters"].get(theater, 0) + 1
        code_by_name = groups_client.canonical_store_codes_by_name()
        rows: list[dict[str, Any]] = []
        for item in stats.values():
            theaters = item.pop("theaters")
            item["theater"] = max(theaters, key=theaters.get) if theaters else ""
            if not item["code"] and item["name"] in code_by_name:
                item["code"] = code_by_name[item["name"]]
            rows.append(item)
        rows.sort(key=lambda r: (-r["group_count"], -r["robot_group_count"], r["name"]))
        return rows
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def directory_theaters(db_path: str) -> list[str]:
    """战区选项：chat_store.theater 去重。"""
    if not db_path or not os.path.isfile(db_path):
        return []
    try:
        conn = open_ro(db_path)
    except sqlite3.Error:
        return []
    try:
        return list_theaters(conn)
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def _store_stats(node: dict | None, dataset: str) -> dict:
    return ((node or {}).get(dataset) or {}).get("store_stats") or {}


def collect_store_names(data: dict | None) -> set[str]:
    names: set[str] = set()
    stats = (data or {}).get("stats") or {}
    for scope in ("national", "after_may1"):
        block = stats.get(scope) or {}
        names.update(_store_stats(block, "all"))
        names.update(_store_stats(block, "filter"))
    monthly = (stats.get("monthly") or {}).get("data") or {}
    for month in monthly.values():
        names.update(_store_stats(month, "all"))
        names.update(_store_stats(month, "filter"))
    return names


def _period_rows(all_stats: dict, robot_stats: dict, by_name: dict[str, dict]) -> list[dict[str, Any]]:
    rows = []
    for name in set(all_stats) | set(robot_stats):
        info = by_name.get(name) or {}
        rows.append(
            {
                "name": name,
                "code": info.get("code") or "",
                "theater": info.get("theater") or "",
                "group_count": int(all_stats.get(name) or 0),
                "robot_group_count": int(robot_stats.get(name) or 0),
            }
        )
    rows.sort(key=lambda r: (-r["group_count"], -r["robot_group_count"], r["name"]))
    return rows


def national_rows(directory: list[dict], all_stats: dict, robot_stats: dict) -> list[dict[str, Any]]:
    """全国明细优先用 chat_store 汇总。库里没有的店回退到 data.json 计数。"""
    if not directory:
        return _period_rows(all_stats, robot_stats, {})
    by_name = {row["name"]: dict(row) for row in directory}
    for name in set(all_stats) | set(robot_stats):
        if name in by_name:
            continue
        by_name[name] = {
            "name": name,
            "code": "",
            "theater": "",
            "group_count": int(all_stats.get(name) or 0),
            "robot_group_count": int(robot_stats.get(name) or 0),
        }
    rows = list(by_name.values())
    rows.sort(key=lambda r: (-r["group_count"], -r["robot_group_count"], r["name"]))
    return rows


def _pack(rows: list[dict]) -> dict[str, Any]:
    all_rows = [row for row in rows if int(row.get("group_count") or 0) > 0]
    robot_rows = [row for row in rows if int(row.get("robot_group_count") or 0) > 0]
    return {
        "all_rows": all_rows,
        "robot_rows": robot_rows,
        "all_groups": sum(int(row["group_count"]) for row in all_rows),
        "all_stores": len(all_rows),
        "robot_groups": sum(int(row["robot_group_count"]) for row in robot_rows),
        "robot_stores": len(robot_rows),
    }


def _filter(
    rows: list[dict],
    theater: str,
    query: str,
    segment_stores: set[str] | None = None,
    allowed_stores: set[str] | None = None,
) -> list[dict]:
    return [
        row
        for row in rows
        if row_visible(row, theater, query)
        and (segment_stores is None or (row.get("name") or "") in segment_stores)
        and (allowed_stores is None or (row.get("name") or "") in allowed_stores)
    ]


def scope_data_for_stores(data: dict | None, allowed_stores: set[str] | None) -> dict | None:
    """按绑定门店集合裁剪 data.json 汇总与月度结构，避免门店角色看到他店或全国统计。"""
    if data is None or allowed_stores is None:
        return data

    def _clip_dataset(node: dict | None) -> dict[str, Any]:
        raw = ((node or {}).get("store_stats") or {})
        clipped = {name: int(cnt) for name, cnt in raw.items() if name in allowed_stores}
        return {
            "group_count": sum(clipped.values()),
            "store_count": len(clipped),
            "store_stats": clipped,
        }

    stats = data.get("stats") or {}
    nat = stats.get("national") or {}
    nat_all = _clip_dataset(nat.get("all"))
    nat_flt = _clip_dataset(nat.get("filter"))
    after = stats.get("after_may1") or {}
    after_all = _clip_dataset(after.get("all"))
    after_flt = _clip_dataset(after.get("filter"))

    monthly = stats.get("monthly") or {}
    monthly_data = {}
    for month_key, bucket in (monthly.get("data") or {}).items():
        if not isinstance(bucket, dict):
            continue
        m_all = _clip_dataset(bucket.get("all"))
        m_flt = _clip_dataset(bucket.get("filter"))
        monthly_data[month_key] = {"all": m_all, "filter": m_flt}

    orig_summary = data.get("summary") or {}
    scoped_summary = {
        **orig_summary,
        "all_total": nat_all["group_count"],
        "all_valid": nat_all["group_count"],
        "all_invalid": 0,
        "filter_total": nat_flt["group_count"],
        "filter_valid": nat_flt["group_count"],
        "filter_invalid": 0,
        "robots": [],
    }
    return {
        "updated_at": data.get("updated_at") or "",
        "summary": scoped_summary,
        "stats": {
            "national": {"all": nat_all, "filter": nat_flt},
            "after_may1": {"all": after_all, "filter": after_flt},
            "monthly": {
                "months": list(monthly.get("months") or []),
                "years": list(monthly.get("years") or []),
                "data": monthly_data,
            },
        },
    }


def build_coverage_view(
    data: dict | None,
    theater: str,
    query: str,
    db_path: str,
    segment: str = "",
    allowed_stores: set[str] | None = None,
) -> dict[str, Any]:
    theater = (theater or "").strip()
    query = (query or "").strip()
    segment = (segment or "").strip()
    directory = load_directory(db_path)
    if allowed_stores is not None:
        directory = [row for row in directory if (row.get("name") or "") in allowed_stores]
    by_name = {row["name"]: row for row in directory}
    code_by_name = groups_client.canonical_store_codes_by_name()
    store_meta = {
        row["name"]: {"theater": row.get("theater") or "", "code": row.get("code") or code_by_name.get(row["name"], "")}
        for row in directory
    }
    for name in collect_store_names(data):
        if allowed_stores is not None and name not in allowed_stores:
            continue
        store_meta.setdefault(name, {"theater": "", "code": code_by_name.get(name, "")})

    if allowed_stores is not None:
        theaters = sorted({(row.get("theater") or "").strip() for row in directory if (row.get("theater") or "").strip()})
        segments = []
        segment = ""
        segment_stores = None
    else:
        theaters = directory_theaters(db_path)
        if theater and theater not in theaters:
            theaters = sorted(set(theaters) | {theater})
        segments = [s for s in groups_client.list_segments() if s.get("slug") != "all-active"]
        segment_stores = groups_client.segment_store_names(segment) if segment else None

    stats = (data or {}).get("stats") or {}
    national_block = stats.get("national") or {}
    after_block = stats.get("after_may1") or {}
    national = _pack(
        _filter(
            national_rows(
                directory,
                _store_stats(national_block, "all"),
                _store_stats(national_block, "filter"),
            ),
            theater,
            query,
            segment_stores,
            allowed_stores,
        )
    )
    after = _pack(
        _filter(
            _period_rows(
                _store_stats(after_block, "all"),
                _store_stats(after_block, "filter"),
                by_name,
            ),
            theater,
            query,
            segment_stores,
            allowed_stores,
        )
    )
    qs_pairs = [
        (key, value)
        for key, value in (("theater", theater), ("segment", segment), ("q", query))
        if value
    ]
    return {
        "theater": theater,
        "segment": segment,
        "segments": segments,
        "q": query,
        "theaters": theaters,
        "store_meta": store_meta,
        "list_filter": {"theater": theater, "segment": segment, "q": query},
        "qs": urlencode(qs_pairs),
        "national": national,
        "after_may1": after,
    }


def allowed_store_names(
    data: dict | None,
    theater: str,
    query: str,
    db_path: str,
    segment: str = "",
    allowed_stores: set[str] | None = None,
) -> set[str] | None:
    """无筛选时返回 None（不过滤）。有筛选或存在门店权限范围时返回允许导出的店名。"""
    theater = (theater or "").strip()
    query = (query or "").strip()
    segment = (segment or "").strip()
    if not theater and not query and not segment:
        return set(allowed_stores) if allowed_stores is not None else None
    segment_stores = groups_client.segment_store_names(segment) if segment and allowed_stores is None else None
    directory = load_directory(db_path)
    by_name = {row["name"]: row for row in directory}
    names = set(by_name) | collect_store_names(data)
    if allowed_stores is not None:
        names &= allowed_stores
    allowed: set[str] = set()
    for name in names:
        info = by_name.get(name) or {}
        row = {
            "name": name,
            "code": info.get("code") or "",
            "theater": info.get("theater") or "",
        }
        if row_visible(row, theater, query) and (segment_stores is None or name in segment_stores):
            allowed.add(name)
    return allowed


def coverage_back_href(theater: str = "", q: str = "") -> str:
    """返回拉群覆盖列表，并带上当前战区与门店搜索。"""
    params: dict[str, str] = {}
    theater = (theater or "").strip()
    q = (q or "").strip()
    if theater:
        params["theater"] = theater
    if q:
        params["q"] = q
    if not params:
        return "/"
    return "/?" + urlencode(params)


def theater_href(theater: str, start: str = "", end: str = "", **extra: str) -> str:
    """战区详情页地址；有日期参数时原样带上，供全站战区链接复用。"""
    name = (theater or "").strip()
    if not name:
        return "/"
    params: dict[str, str] = {}
    for key, value in (("start", start), ("end", end), *extra.items()):
        value = str(value or "").strip()
        if value:
            params[key] = value
    query = urlencode(params)
    return "/theater/" + quote(name, safe="") + ("?" + query if query else "")


def theater_coverage(db_path: str, theater: str) -> dict[str, Any]:
    """战区在 chat_store 中的门店群数、机器人覆盖与未归店群。"""
    name = (theater or "").strip()
    empty = {"stores": [], "unassigned": [], "group_count": 0, "robot_count": 0}
    if not name or not db_path or not os.path.isfile(db_path):
        return empty
    try:
        conn = open_ro(db_path)
    except sqlite3.Error:
        return empty
    try:
        stores = [
            {
                "name": row["store"],
                "group_count": int(row["group_count"] or 0),
                "robot_count": int(row["robot_count"] or 0),
            }
            for row in conn.execute(
                """
                SELECT TRIM(store) AS store, COUNT(*) AS group_count,
                       SUM(CASE WHEN in_robot THEN 1 ELSE 0 END) AS robot_count
                FROM chat_store
                WHERE TRIM(IFNULL(store, '')) != '' AND TRIM(IFNULL(theater, '')) = ?
                GROUP BY TRIM(store)
                ORDER BY group_count DESC, robot_count DESC, store
                """,
                (name,),
            )
        ]
        unassigned = [
            {
                "room_id": row["room_id"] or "",
                "group_name": mask_sensitive_text(row["group_name"] or ""),
                "in_robot": int(row["in_robot"] or 0),
            }
            for row in conn.execute(
                """
                SELECT room_id, group_name, in_robot
                FROM chat_store
                WHERE TRIM(IFNULL(store, '')) = '' AND TRIM(IFNULL(theater, '')) = ?
                ORDER BY group_name, room_id
                """,
                (name,),
            )
        ]
    except sqlite3.Error:
        return empty
    finally:
        conn.close()
    return {
        "stores": stores,
        "unassigned": unassigned,
        "group_count": sum(row["group_count"] for row in stores) + len(unassigned),
        "robot_count": sum(row["robot_count"] for row in stores)
        + sum(1 for row in unassigned if row["in_robot"]),
    }


def store_page_href(
    name: str,
    *,
    code: str = "",
    start: str = "",
    end: str = "",
    theater: str = "",
    q: str = "",
) -> str:
    """生成企业微信管理单店页站内链接：存在标准门店编码时优先指向 `/stores/<CODE>`，否则兼容回退 `/store/<name>`。"""
    params: dict[str, str] = {}
    if str(start or "").strip():
        params["start"] = str(start).strip()
    if str(end or "").strip():
        params["end"] = str(end).strip()
    if str(theater or "").strip():
        params["theater"] = str(theater).strip()
    if str(q or "").strip():
        params["back_q"] = str(q).strip()
    resolved_code = str(code or "").strip().upper() or groups_client.resolve_store_code(name)
    qs = ("?" + urlencode(params)) if params else ""
    if resolved_code:
        return "/stores/" + quote(resolved_code, safe="") + qs
    return "/store/" + quote(str(name or "").strip(), safe="") + qs


def coverage_store_href(
    name: str,
    theater: str = "",
    q: str = "",
    *,
    code: str = "",
    start: str = "",
    end: str = "",
) -> str:
    """以门店编码（优先）或门店名生成稳定地址；首页搜索另存为 back_q，避免影响群名搜索。"""
    return store_page_href(name, code=code, start=start, end=end, theater=theater, q=q)


def _primary_theater(counts: dict[str, int]) -> str:
    if not counts:
        return ""
    return sorted(counts.items(), key=lambda item: (-item[1], item[0]))[0][0]


def _group_row(row: sqlite3.Row) -> dict[str, Any]:
    in_robot = 1 if int(row["in_robot"] or 0) else 0
    return {
        "room_id": row["room_id"],
        "group_name": row["group_name"] or "",
        "in_robot": in_robot,
        "create_time": row["create_time"] or "",
    }


def _merge_rules(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """同一条客户消息命中多条规则时合成一行，规则名并列。"""
    out: dict[str, dict[str, Any]] = {}
    for ev in items:
        key = ev.get("msg_id") or id(ev)
        cur = out.get(key)
        if cur is None:
            out[key] = dict(ev)
            continue
        names = [n for n in (cur.get("rule_name") or "").split(" / ") if n]
        if ev.get("rule_name") and ev["rule_name"] not in names:
            names.append(ev["rule_name"])
        cur["rule_name"] = " / ".join(sorted(names))
        if not (cur.get("exclude_reason") or "") or ev.get("exclude_reason") == "":
            cur["exclude_reason"] = cur.get("exclude_reason") or ""
    merged = list(out.values())
    merged.sort(key=lambda e: (e.get("created_at") or "", e.get("msg_id") or ""), reverse=True)
    return merged


def store_coverage_detail(
    conn: sqlite3.Connection, store: str, *, q: str = "", group_from: str = "",
    group_to: str = "", date_from: str = "", date_to: str = "",
) -> dict[str, Any] | None:
    """一家门店的群名单。pending 为 in_robot 为 0 的群，robot 为已拉入的群。"""
    name = (store or "").strip()
    if not name:
        return None
    cols = {row[1] for row in conn.execute("PRAGMA table_info(chat_store)")}
    create_col = "create_time" if "create_time" in cols else "NULL AS create_time"
    rows = conn.execute(
        f"SELECT room_id, store, theater, group_name, in_robot, {create_col} FROM chat_store "
        "WHERE TRIM(store) = ?",
        (name,),
    ).fetchall()
    theaters: dict[str, int] = {}
    pending = []
    robot = []
    query = q.casefold()
    for row in rows:
        item = _group_row(row)
        day = item["create_time"][:10]
        if (not query or query in (item["group_name"] + " " + item["room_id"]).casefold()) and (
            not day or ((not group_from or day >= group_from) and (not group_to or day <= group_to))
        ):
            (robot if item["in_robot"] else pending).append(item)
        label = (row["theater"] or "").strip()
        if label:
            theaters[label] = theaters.get(label, 0) + 1
    pending.sort(key=lambda item: (item["group_name"].casefold(), item["room_id"]))
    robot.sort(key=lambda item: (item["group_name"].casefold(), item["room_id"]))
    event_cols = {row[1] for row in conn.execute("PRAGMA table_info(timeout_event)")}
    room_name = "e.room_name" if "room_name" in event_cols else "NULL"
    events = []
    excluded = []
    dup_rows = []
    has_events = False
    if event_cols:
        for row in conn.execute(
            f"SELECT e.*, COALESCE(NULLIF({room_name}, ''), NULLIF(c.group_name, ''), '') AS group_name "
            "FROM timeout_event e LEFT JOIN chat_store c ON c.room_id = e.room_id "
            "WHERE TRIM(e.store) = ? ORDER BY e.created_at DESC, e.msg_id, e.rule_id", (name,)
        ):
            has_events = True
            event = dict(row)
            day = event["created_at"][:10]
            text = " ".join(str(event.get(key) or "") for key in ("group_name", "rule_name", "msg_id", "room_id", "content", "exclude_reason"))
            if (not query or query in text.casefold()) and (not date_from or day >= date_from) and (not date_to or day <= date_to):
                reason = event.get("exclude_reason") or ""
                if not reason:
                    events.append(event)
                elif reason == "重复触发(同一消息)":  # 同一消息命中第二条规则：并到首条
                    dup_rows.append(event)
                else:
                    excluded.append(event)
    events = _merge_rules(events + dup_rows)
    excluded = _merge_rules(excluded)
    if not rows and not has_events:
        return None
    for item in pending:
        item["group_name"] = mask_sensitive_text(item.get("group_name") or "")
    for item in robot:
        item["group_name"] = mask_sensitive_text(item.get("group_name") or "")
    for ev in (*events, *excluded):
        ev["content"] = mask_sensitive_text(ev.get("content") or "")
        ev["group_name"] = mask_sensitive_text(ev.get("group_name") or "")
        if "room_name" in ev and ev["room_name"] is not None:
            ev["room_name"] = mask_sensitive_text(ev["room_name"])
        ev["exclude_reason"] = mask_sensitive_text(ev.get("exclude_reason") or "")
    return {
        "store": name,
        "theater": _primary_theater(theaters),
        "group_count": len(rows),
        "robot_count": sum(bool(row["in_robot"]) for row in rows),
        "pending_count": sum(not row["in_robot"] for row in rows),
        "events": events,
        "excluded": excluded,
        "pending": pending,
        "robot": robot,
    }
