"""超时提醒统计查询。"""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from timeout_store import connect, connect_ro, get_meta, is_readonly_open_error, list_imports
from date_ranges import parse_range
import groups_client

SHANGHAI = ZoneInfo("Asia/Shanghai")


def db_path(root: str) -> str:
    return os.path.join(root, "timeout.db")


db_path_fn = db_path


def _open(root: str, *, db_path: str | None = None) -> sqlite3.Connection | None:
    path = db_path or db_path_fn(root)
    if not os.path.isfile(path):
        return None
    try:
        return connect(path)
    except sqlite3.OperationalError as exc:
        if not is_readonly_open_error(exc):
            raise
        return connect_ro(path)


def _parse_date(value: str | None, fallback: date) -> date:
    if not value:
        return fallback
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return fallback


def _align_start(day: date, grain: str) -> date:
    if grain == "month":
        return date(day.year, day.month, 1)
    if grain == "quarter":
        month = ((day.month - 1) // 3) * 3 + 1
        return date(day.year, month, 1)
    return day


def _next_bucket(day: date, grain: str) -> date:
    if grain == "day":
        return day + timedelta(days=1)
    if grain == "month":
        if day.month == 12:
            return date(day.year + 1, 1, 1)
        return date(day.year, day.month + 1, 1)
    month = day.month + 3
    if month > 12:
        return date(day.year + 1, month - 12, 1)
    return date(day.year, month, 1)


def _bucket_label(day: date, grain: str) -> str:
    if grain == "day":
        return day.isoformat()
    if grain == "month":
        return day.strftime("%Y-%m")
    return f"{day.year}-Q{(day.month - 1) // 3 + 1}"


def _iter_labels(start: date, end: date, grain: str) -> list[str]:
    start = _align_start(start, grain)
    labels: list[str] = []
    cur = start
    while cur <= end:
        labels.append(_bucket_label(cur, grain))
        cur = _next_bucket(cur, grain)
    return labels


def _bucket_sql(grain: str) -> str:
    if grain == "day":
        return "substr(created_at, 1, 10)"
    if grain == "month":
        return "substr(created_at, 1, 7)"
    return (
        "printf('%s-Q%s', substr(created_at, 1, 4), "
        "((CAST(substr(created_at, 6, 2) AS INTEGER) - 1) / 3) + 1)"
    )


def _scope_clause(
    scope: str,
    ident: str,
    theater: str = "",
    q: str = "",
    rule_id: str = "",
    allowed_stores: set[str] | None = None,
) -> tuple[str, list[Any]]:
    """战区、门店搜索、规则与门店行级权限筛选同时生效。未传 theater/q 时仍兼容 scope=theater|store。"""
    clauses: list[str] = []
    params: list[Any] = []
    theater = (theater or "").strip()
    q = (q or "").strip()
    ident = (ident or "").strip()
    rule_id = (rule_id or "").strip()
    if allowed_stores is not None:
        cleaned = sorted({str(s).strip() for s in allowed_stores if str(s).strip()})
        if not cleaned:
            clauses.append("1 = 0")
        else:
            placeholders = ",".join("?" for _ in cleaned)
            clauses.append(f"TRIM(IFNULL(store, '')) IN ({placeholders})")
            params.extend(cleaned)
    if theater:
        clauses.append("theater = ?")
        params.append(theater)
    elif scope == "theater" and ident:
        clauses.append("theater = ?")
        params.append(ident)
    if q:
        clauses.append("instr(lower(store), lower(?)) > 0")
        params.append(q)
    elif scope == "store" and ident:
        clauses.append("store = ?")
        params.append(ident)
    if rule_id:
        clauses.append("rule_id = ?")
        params.append(rule_id)
    if not clauses:
        return "", []
    return " AND " + " AND ".join(clauses), params


def _parse_extra(raw: Any) -> dict[str, Any]:
    if not raw:
        return {}
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError):
        return {}


def _load_rules(conn: sqlite3.Connection) -> tuple[list[dict[str, Any]], bool]:
    """加载规则定义，返回 (规则列表, 是否以 calc_rule 为权威规则源)。"""
    has_calc = (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='calc_rule'"
        ).fetchone()
        is not None
    )
    if has_calc:
        calc_count = conn.execute("SELECT COUNT(*) FROM calc_rule").fetchone()[0]
        seeded = get_meta(conn, "rules_seeded") == "1"
        if calc_count > 0 or seeded:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(calc_rule)")}
            has_kpi_col = "counts_for_kpi" in cols
            seen: set[str] = set()
            rules: list[dict[str, Any]] = []
            for row in conn.execute(
                "SELECT * FROM calc_rule ORDER BY rule_key, effective_from DESC, id DESC"
            ):
                rk = row["rule_key"]
                if rk in seen:
                    continue
                seen.add(rk)
                rules.append(
                    {
                        "rule_id": rk,
                        "rule_name": row["name"] or rk,
                        "chat_time_out": int(row["minutes"]) if row["minutes"] is not None else None,
                        "enabled": bool(row["enabled"]),
                        "counts_for_kpi": bool(row["counts_for_kpi"]) if has_kpi_col else True,
                        "effective_from": row["effective_from"],
                        "effective_to": row["effective_to"],
                    }
                )
            rules.sort(
                key=lambda r: (
                    not r["enabled"],
                    r["chat_time_out"] if r["chat_time_out"] is not None else 9999,
                    r["rule_name"],
                    r["rule_id"],
                )
            )
            return rules, True

    rules = []
    for row in conn.execute(
        "SELECT rule_id, rule_name, chat_time_out, extra FROM timeout_rule "
        "ORDER BY chat_time_out, rule_name"
    ):
        extra = _parse_extra(row["extra"])
        rules.append(
            {
                "rule_id": row["rule_id"],
                "rule_name": row["rule_name"] or row["rule_id"],
                "chat_time_out": int(row["chat_time_out"]) if row["chat_time_out"] is not None else None,
                "enabled": bool(extra.get("enabled", True)),
                "counts_for_kpi": bool(extra.get("counts_for_kpi", True)),
                "effective_from": None,
                "effective_to": None,
            }
        )
    if rules:
        rules.sort(
            key=lambda r: (
                not r["enabled"],
                r["chat_time_out"] if r["chat_time_out"] is not None else 9999,
                r["rule_name"],
                r["rule_id"],
            )
        )
    return rules, False


def _rule_totals(
    conn: sqlite3.Connection,
    where: str,
    params: list[Any],
    *,
    rule_lookup: dict[str, dict[str, Any]] | None = None,
    configured_rules: list[dict[str, Any]] | None = None,
    target_rule: str = "",
    include_empty_enabled: bool = False,
) -> list[dict[str, Any]]:
    """按规则聚合「计入」的触发次数，/timeout 规则卡与战区页共用同一口径。"""
    lookup = rule_lookup or {}
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in conn.execute(
        f"""
        SELECT rule_id, MAX(rule_name) AS rule_name,
               COUNT(*) AS triggers,
               COUNT(DISTINCT msg_id) AS messages,
               COUNT(DISTINCT room_id) AS rooms
        FROM timeout_event
        WHERE {where}
        GROUP BY rule_id
        ORDER BY triggers DESC
        """,
        params,
    ):
        rid = row["rule_id"]
        info = lookup.get(rid)
        seen.add(rid)
        items.append(
            {
                "rule_id": rid,
                "rule_name": (info["rule_name"] if info and info.get("rule_name") else None)
                or row["rule_name"]
                or rid,
                "triggers": int(row["triggers"]),
                "messages": int(row["messages"]),
                "rooms": int(row["rooms"]),
                "counts_for_kpi": bool(info["counts_for_kpi"]) if info else True,
                "enabled": bool(info["enabled"]) if info else True,
                "minutes": info["chat_time_out"] if info else None,
            }
        )
    if include_empty_enabled and configured_rules:
        for info in configured_rules:
            rid = info["rule_id"]
            if rid in seen:
                continue
            if target_rule and rid != target_rule:
                continue
            if not info["enabled"] and rid != target_rule:
                continue
            seen.add(rid)
            items.append(
                {
                    "rule_id": rid,
                    "rule_name": info["rule_name"] or rid,
                    "triggers": 0,
                    "messages": 0,
                    "rooms": 0,
                    "counts_for_kpi": bool(info["counts_for_kpi"]),
                    "enabled": bool(info["enabled"]),
                    "minutes": info["chat_time_out"],
                }
            )
    items.sort(
        key=lambda r: (
            -r["triggers"],
            not r["enabled"],
            r["minutes"] if r["minutes"] is not None else 9999,
            r["rule_name"],
            r["rule_id"],
        )
    )
    return items


def query_rule_totals(
    root: str,
    *,
    start: str | None = None,
    end: str | None = None,
    theater: str = "",
    q: str = "",
    rule_id: str = "",
    allowed_stores: set[str] | None = None,
    db_path: str | None = None,
) -> list[dict[str, Any]]:
    """复用 /timeout 图表同一套 WHERE，供战区页取规则卡数值。"""
    start_d, end_d = parse_range(start, end)
    start_sql = start_d.isoformat() + " 00:00:00"
    end_sql = (end_d + timedelta(days=1)).isoformat() + " 00:00:00"
    conn = _open(root, db_path=db_path)
    if conn is None:
        return []
    try:
        configured_rules, authoritative = _load_rules(conn)
        rule_lookup = {r["rule_id"]: r for r in configured_rules}
        extra, extra_params = _scope_clause(
            "national", "", theater=theater, q=q, rule_id=rule_id, allowed_stores=allowed_stores
        )
        auth_clause = ""
        auth_params: list[Any] = []
        if authoritative:
            if configured_rules:
                placeholders = ",".join("?" for _ in configured_rules)
                auth_clause = f" AND rule_id IN ({placeholders})"
                auth_params = [r["rule_id"] for r in configured_rules]
            else:
                auth_clause = " AND 1 = 0"
        where = (
            f"created_at >= ? AND created_at < ?{extra}{auth_clause}"
            " AND ifnull(exclude_reason, '') IN ('', '重复触发(同一消息)')"
        )
        return _rule_totals(
            conn,
            where,
            [start_sql, end_sql, *extra_params, *auth_params],
            rule_lookup=rule_lookup,
        )
    finally:
        conn.close()


def query_meta(
    root: str,
    *,
    allowed_stores: set[str] | None = None,
    db_path: str | None = None,
) -> dict[str, Any]:
    today = datetime.now(SHANGHAI).date()
    empty = {
        "theaters": [],
        "stores": [],
        "rules": [],
        "imports": [],
        "min_date": None,
        "max_date": None,
        "updated_at": None,
        "event_count": 0,
    }
    conn = _open(root, db_path=db_path)
    if conn is None:
        return empty
    try:
        store_clause = ""
        store_params: list[Any] = []
        if allowed_stores is not None:
            cleaned = sorted({str(s).strip() for s in allowed_stores if str(s).strip()})
            if not cleaned:
                store_clause = " AND 1 = 0"
            else:
                placeholders = ",".join("?" for _ in cleaned)
                store_clause = f" AND TRIM(IFNULL(store, '')) IN ({placeholders})"
                store_params = cleaned

        theaters = [
            row["theater"]
            for row in conn.execute(
                "SELECT DISTINCT theater FROM timeout_event "
                f"WHERE theater IS NOT NULL AND theater != ''{store_clause} ORDER BY theater",
                store_params,
            )
        ]
        stores = [
            {"name": row["store"], "theater": row["theater"] or ""}
            for row in conn.execute(
                "SELECT store, MAX(theater) AS theater FROM timeout_event "
                f"WHERE store IS NOT NULL AND store != ''{store_clause} GROUP BY store ORDER BY store",
                store_params,
            )
        ]
        configured_rules, authoritative = _load_rules(conn)
        rules = [
            {
                "rule_id": r["rule_id"],
                "rule_name": r["rule_name"],
                "chat_time_out": r["chat_time_out"],
                "enabled": r["enabled"],
                "counts_for_kpi": r["counts_for_kpi"],
            }
            for r in configured_rules
        ]
        if not rules and not authoritative:
            rules = [
                {
                    "rule_id": row["rule_id"],
                    "rule_name": row["rule_name"],
                    "chat_time_out": None,
                    "enabled": True,
                    "counts_for_kpi": True,
                }
                for row in conn.execute(
                    f"SELECT DISTINCT rule_id, rule_name FROM timeout_event WHERE 1=1{store_clause} ORDER BY rule_name",
                    store_params,
                )
            ]
        bounds = conn.execute(
            "SELECT MIN(substr(created_at,1,10)) AS min_d, MAX(substr(created_at,1,10)) AS max_d, COUNT(*) AS n "
            f"FROM timeout_event WHERE 1=1{store_clause}",
            store_params,
        ).fetchone()
        return {
            "theaters": theaters,
            "stores": stores,
            "rules": rules,
            "imports": [],
            "source": "api",
            "last_run": get_meta(conn, "last_run"),
            "min_date": bounds["min_d"] if bounds else None,
            "max_date": bounds["max_d"] if bounds else today.isoformat(),
            "updated_at": get_meta(conn, "updated_at"),
            "event_count": int(bounds["n"] or 0) if bounds else 0,
        }
    finally:
        conn.close()


def query_chart(
    root: str,
    *,
    scope: str = "national",
    ident: str = "",
    grain: str = "month",
    start: str | None = None,
    end: str | None = None,
    theater: str = "",
    q: str = "",
    rule_id: str = "",
    allowed_stores: set[str] | None = None,
    db_path: str | None = None,
) -> dict[str, Any]:
    if grain not in {"day", "month", "quarter"}:
        grain = "month"
    if scope not in {"national", "theater", "store"}:
        scope = "national"

    start_d, end_d = parse_range(start, end)
    start_sql = start_d.isoformat() + " 00:00:00"
    end_sql = (end_d + timedelta(days=1)).isoformat() + " 00:00:00"
    labels = _iter_labels(start_d, end_d, grain)
    empty_totals = {
        "triggers": 0,
        "messages": 0,
        "kpi_messages": 0,
        "rooms": 0,
        "stores": 0,
        "excluded": 0,
        "llm_excluded": 0,
        "rules": [],
    }
    empty = {
        "labels": labels,
        "series": [],
        "rules": [],
        "totals": empty_totals,
        "stores": [],
        "grain": grain,
        "scope": scope,
        "id": ident,
        "theater": (theater or "").strip(),
        "q": (q or "").strip(),
        "rule_id": (rule_id or "").strip(),
        "start": start_d.isoformat(),
        "end": end_d.isoformat(),
    }
    conn = _open(root, db_path=db_path)
    if conn is None:
        return empty
    try:
        configured_rules, authoritative = _load_rules(conn)
        rule_lookup = {r["rule_id"]: r for r in configured_rules}
        extra, extra_params = _scope_clause(
            scope, ident, theater=theater, q=q, rule_id=rule_id, allowed_stores=allowed_stores
        )
        auth_clause = ""
        auth_params: list[Any] = []
        if authoritative:
            if configured_rules:
                placeholders = ",".join("?" for _ in configured_rules)
                auth_clause = f" AND rule_id IN ({placeholders})"
                auth_params = [r["rule_id"] for r in configured_rules]
            else:
                auth_clause = " AND 1 = 0"
        base_where = f"created_at >= ? AND created_at < ?{extra}{auth_clause}"
        # 计入 = 未被剔除；同一消息命中多条规则时「重复触发」也按各规则计次，但消息数去重
        where = base_where + " AND ifnull(exclude_reason, '') IN ('', '重复触发(同一消息)')"
        params: list[Any] = [start_sql, end_sql, *extra_params, *auth_params]
        bucket = _bucket_sql(grain)

        rule_rows = list(
            conn.execute(
                f"""
                SELECT {bucket} AS bucket, rule_id, MAX(rule_name) AS rule_name,
                       COUNT(*) AS triggers,
                       COUNT(DISTINCT msg_id) AS messages,
                       COUNT(DISTINCT room_id) AS rooms
                FROM timeout_event
                WHERE {where}
                GROUP BY bucket, rule_id
                """,
                params,
            )
        )
        summary_by_bucket: dict[str, dict[str, int]] = {
            row["bucket"]: {
                "triggers": int(row["triggers"]),
                "messages": int(row["messages"]),
                "rooms": int(row["rooms"]),
                "stores": int(row["stores"]),
            }
            for row in conn.execute(
                f"""
                SELECT {bucket} AS bucket,
                       COUNT(*) AS triggers,
                       COUNT(DISTINCT msg_id) AS messages,
                       COUNT(DISTINCT room_id) AS rooms,
                       COUNT(DISTINCT CASE WHEN store IS NOT NULL AND store != '' THEN store END) AS stores
                FROM timeout_event
                WHERE {where}
                GROUP BY bucket
                """,
                params,
            )
        }
        excluded_by_bucket: dict[str, int] = {
            row["bucket"]: int(row["excluded"])
            for row in conn.execute(
                f"""
                SELECT {bucket} AS bucket, COUNT(*) AS excluded
                FROM timeout_event
                WHERE {base_where} AND ifnull(exclude_reason, '') NOT IN ('', '重复触发(同一消息)')
                GROUP BY bucket
                """,
                params,
            )
        }

        by_rule: dict[str, dict[str, int]] = {}
        observed_names: dict[str, str] = {}
        for row in rule_rows:
            rid = row["rule_id"]
            observed_names[rid] = row["rule_name"] or rid
            by_rule.setdefault(rid, {})[row["bucket"]] = int(row["triggers"])

        rules_catalog: list[dict[str, Any]] = list(configured_rules)
        seen: set[str] = {r["rule_id"] for r in rules_catalog}
        if not authoritative:
            for row in rule_rows:
                rid = row["rule_id"]
                if rid not in seen:
                    rules_catalog.append(
                        {
                            "rule_id": rid,
                            "rule_name": observed_names.get(rid, rid),
                            "chat_time_out": None,
                            "enabled": True,
                            "counts_for_kpi": True,
                        }
                    )
                    seen.add(rid)

        target_rule = (rule_id or "").strip()
        if target_rule:
            chart_rules = [r for r in rules_catalog if r["rule_id"] == target_rule]
        else:
            # 启用中的规则全部纳入（含 0 触发的新建规则）；已停用规则仅在区间内有历史触发时保留
            chart_rules = [
                r for r in rules_catalog if r["enabled"] or r["rule_id"] in by_rule
            ]

        kpi_rule_ids = [r["rule_id"] for r in chart_rules if r["counts_for_kpi"]]
        if kpi_rule_ids:
            kpi_placeholders = ",".join("?" for _ in kpi_rule_ids)
            kpi_where = f"{where} AND rule_id IN ({kpi_placeholders})"
            kpi_params = [*params, *kpi_rule_ids]
            kpi_msg_by_bucket = {
                row["bucket"]: int(row["messages"])
                for row in conn.execute(
                    f"""
                    SELECT {bucket} AS bucket, COUNT(DISTINCT msg_id) AS messages
                    FROM timeout_event
                    WHERE {kpi_where}
                    GROUP BY bucket
                    """,
                    kpi_params,
                )
            }
            kpi_total_row = conn.execute(
                f"""
                SELECT COUNT(DISTINCT msg_id) AS messages
                FROM timeout_event
                WHERE {kpi_where}
                """,
                kpi_params,
            ).fetchone()
            kpi_messages_total = int(kpi_total_row["messages"] or 0) if kpi_total_row else 0
        else:
            kpi_msg_by_bucket = {}
            kpi_messages_total = 0

        has_kpi_rule = bool(kpi_rule_ids)
        has_non_kpi_rule = any(not r["counts_for_kpi"] for r in chart_rules)
        if target_rule:
            default_kpi_msg = False
            default_all_msg = False
        elif has_kpi_rule and has_non_kpi_rule:
            default_kpi_msg = True
            default_all_msg = True
        elif has_kpi_rule:
            default_kpi_msg = True
            default_all_msg = False
        else:
            default_kpi_msg = False
            default_all_msg = True

        series: list[dict[str, Any]] = [
            {
                "key": "kpi_messages",
                "name": "计入 KPI 消息数",
                "kind": "summary",
                "unit": "条",
                "counts_for_kpi": True,
                "default_selected": default_kpi_msg,
                "data": [kpi_msg_by_bucket.get(label, 0) for label in labels],
            },
            {
                "key": "messages",
                "name": "有效超时消息数",
                "kind": "summary",
                "unit": "条",
                "counts_for_kpi": None,
                "default_selected": default_all_msg,
                "data": [summary_by_bucket.get(label, {}).get("messages", 0) for label in labels],
            },
            {
                "key": "triggers",
                "name": "规则触发次数",
                "kind": "summary",
                "unit": "次",
                "counts_for_kpi": None,
                "default_selected": False,
                "data": [summary_by_bucket.get(label, {}).get("triggers", 0) for label in labels],
            },
            {
                "key": "rooms",
                "name": "触发群数",
                "kind": "summary",
                "unit": "个",
                "counts_for_kpi": None,
                "default_selected": False,
                "data": [summary_by_bucket.get(label, {}).get("rooms", 0) for label in labels],
            },
            {
                "key": "stores",
                "name": "涉及门店数",
                "kind": "summary",
                "unit": "家",
                "counts_for_kpi": None,
                "default_selected": False,
                "data": [summary_by_bucket.get(label, {}).get("stores", 0) for label in labels],
            },
            {
                "key": "excluded",
                "name": "已剔除数",
                "kind": "summary",
                "unit": "条",
                "counts_for_kpi": None,
                "default_selected": False,
                "data": [excluded_by_bucket.get(label, 0) for label in labels],
            },
        ]

        for meta in chart_rules:
            rid = meta["rule_id"]
            name = meta["rule_name"] or observed_names.get(rid, rid)
            series.append(
                {
                    "key": f"rule:{rid}",
                    "name": name,
                    "kind": "rule",
                    "unit": "次",
                    "rule_id": rid,
                    "minutes": meta["chat_time_out"],
                    "enabled": bool(meta["enabled"]),
                    "counts_for_kpi": bool(meta["counts_for_kpi"]),
                    "default_selected": True if target_rule else bool(meta["enabled"]),
                    "data": [by_rule.get(rid, {}).get(label, 0) for label in labels],
                }
            )

        totals_row = conn.execute(
            f"""
            SELECT COUNT(*) AS triggers,
                   COUNT(DISTINCT msg_id) AS messages,
                   COUNT(DISTINCT room_id) AS rooms,
                   COUNT(DISTINCT CASE WHEN store IS NOT NULL AND store != '' THEN store END) AS stores
            FROM timeout_event
            WHERE {where}
            """,
            params,
        ).fetchone()
        excluded_row = conn.execute(
            f"""
            SELECT COUNT(*) AS n,
                   SUM(CASE WHEN exclude_reason LIKE 'LLM%' OR exclude_reason LIKE '复核剔除%' THEN 1 ELSE 0 END) AS llm
            FROM timeout_event
            WHERE {base_where} AND ifnull(exclude_reason, '') NOT IN ('', '重复触发(同一消息)')
            """,
            params,
        ).fetchone()
        rule_totals = _rule_totals(
            conn,
            where,
            params,
            rule_lookup=rule_lookup,
            configured_rules=configured_rules,
            target_rule=target_rule,
            include_empty_enabled=True,
        )
        code_by_name = groups_client.canonical_store_codes_by_name()
        store_rows = [
            {
                "store": row["store"],
                "store_code": code_by_name.get(str(row["store"] or "").strip()) or groups_client.resolve_store_code(row["store"]),
                "theater": row["theater"] or "",
                "messages": int(row["messages"]),
                "rooms": int(row["rooms"]),
                "triggers": int(row["triggers"]),
                "by_rule": {},
            }
            for row in conn.execute(
                f"""
                SELECT store, MAX(theater) AS theater,
                       COUNT(*) AS triggers,
                       COUNT(DISTINCT msg_id) AS messages,
                       COUNT(DISTINCT room_id) AS rooms
                FROM timeout_event
                WHERE {where} AND store IS NOT NULL AND store != ''
                GROUP BY store
                ORDER BY messages DESC, store
                """,
                params,
            )
        ]
        store_index = {row["store"]: row for row in store_rows}
        for row in conn.execute(
            f"""
            SELECT store, rule_id, MAX(rule_name) AS rule_name, COUNT(*) AS triggers
            FROM timeout_event
            WHERE {where} AND store IS NOT NULL AND store != ''
            GROUP BY store, rule_id
            """,
            params,
        ):
            target = store_index.get(row["store"])
            if target is not None:
                info = rule_lookup.get(row["rule_id"])
                target["by_rule"][row["rule_id"]] = {
                    "rule_name": (info["rule_name"] if info and info.get("rule_name") else None)
                    or row["rule_name"]
                    or row["rule_id"],
                    "triggers": int(row["triggers"]),
                }

        return {
            "labels": labels,
            "series": series,
            "rules": [
                {
                    "rule_id": r["rule_id"],
                    "rule_name": r["rule_name"],
                    "minutes": r["chat_time_out"],
                    "enabled": bool(r["enabled"]),
                    "counts_for_kpi": bool(r["counts_for_kpi"]),
                }
                for r in chart_rules
            ],
            "totals": {
                "triggers": int(totals_row["triggers"] or 0) if totals_row else 0,
                "messages": int(totals_row["messages"] or 0) if totals_row else 0,
                "kpi_messages": kpi_messages_total,
                "rooms": int(totals_row["rooms"] or 0) if totals_row else 0,
                "stores": int(totals_row["stores"] or 0) if totals_row else 0,
                "excluded": int(excluded_row["n"] or 0) if excluded_row else 0,
                "llm_excluded": int(excluded_row["llm"] or 0) if excluded_row else 0,
                "rules": rule_totals,
            },
            "stores": store_rows,
            "grain": grain,
            "scope": scope,
            "id": ident,
            "theater": (theater or "").strip(),
            "q": (q or "").strip(),
            "rule_id": target_rule,
            "start": start_d.isoformat(),
            "end": end_d.isoformat(),
        }
    finally:
        conn.close()
