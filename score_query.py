"""从 timeout.db 和已导入的 Excel 重算门店超时评分。

消息正文只在计算时从 input_file 对照，不写入仓库。Excel 缺失时仍可按群和时间做
去重与 30 分钟合并，话术类规则会跳过没有正文的事件。
"""

from __future__ import annotations

import logging
import os
import sqlite3
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from privacy_mask import mask_sensitive_text
from score_llm import apply_verdicts, cache_get, llm_configured, review_status
from score_math import MERGE_MAP, StoreInput, score_stores
from score_rules import classify_events
from timeout_excel import _cell, _msg_id, _parse_trigger_time
from timeout_store import connect, connect_ro, is_readonly_open_error
from date_ranges import parse_range

log = logging.getLogger(__name__)
SHANGHAI = ZoneInfo("Asia/Shanghai")


def last_quarter(today: date) -> tuple[date, date]:
    quarter = (today.month - 1) // 3
    if quarter == 0:
        year = today.year - 1
        start_month = 10
    else:
        year = today.year
        start_month = (quarter - 1) * 3 + 1
    start = date(year, start_month, 1)
    end_month = start_month + 2
    if end_month == 12:
        end = date(year, 12, 31)
    else:
        end = date(year, end_month + 1, 1) - timedelta(days=1)
    return start, end


def build_report(
    root: str,
    start: date,
    end: date,
    *,
    use_llm: bool | None = None,
    db_path: str | None = None,
) -> dict[str, Any]:
    events, unmatched, missing_message, llm_meta = prepare_events(
        root, start, end, use_llm=use_llm, db_path=db_path
    )
    stores = _score_from_events(root, events, db_path=db_path)
    mu = stores[0]["mu"] if stores else 0.0
    ranked = sum(1 for row in stores if row["kind"] in ("", "merge"))
    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "m": 20,
        "mu": mu,
        "mu_per_100": mu * 100,
        "ranked": ranked,
        "unmatched": unmatched,
        "missing_message": missing_message,
        "stores": _sort_rows(stores),
        **llm_meta,
    }


def build_theater_report(
    root: str,
    theater: str,
    start: date,
    end: date,
    *,
    allowed_stores: set[str] | None = None,
    db_path: str | None = None,
) -> dict[str, Any]:
    """按战区聚合评分行；KPI 数来自 build_report，与 /score 的战区筛选完全同口径。

    仅展示数复用 /timeout 规则卡的同一查询（timeout_query.query_rule_totals），
    只看 counts_for_kpi=0 的规则触发次数，避免自己重算导致与超时页不一致。
    """
    name = (theater or "").strip()
    report = build_report(root, start, end, db_path=db_path)
    rows = [
        row
        for row in report.get("stores") or []
        if (row.get("theater") or "").strip() == name
        and (allowed_stores is None or (row.get("name") or "") in allowed_stores)
    ]
    display_only: int | None = 0
    display_only_rules: list[str] = []
    display_only_state = "none"
    if name:
        try:
            from timeout_algo import non_kpi_rules
            from timeout_query import query_rule_totals

            non_kpi_ids, non_kpi_names = non_kpi_rules(root, db_path=db_path)
            display_only_rules = sorted(non_kpi_names or non_kpi_ids)
            if non_kpi_ids:
                totals = query_rule_totals(
                    root,
                    start=start.isoformat(),
                    end=end.isoformat(),
                    theater=name,
                    allowed_stores=allowed_stores,
                    db_path=db_path,
                )
                display_only = sum(
                    int(row.get("triggers") or 0)
                    for row in totals
                    if (row.get("rule_id") or "") in non_kpi_ids
                )
                display_only_state = "ok"
            else:
                display_only = 0
                display_only_state = "none"
        except Exception:
            log.exception(
                "读取战区仅展示规则统计失败 theater=%s start=%s end=%s",
                name,
                start.isoformat(),
                end.isoformat(),
            )
            display_only = None
            display_only_state = "error"
    return {
        "theater": name,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "stores": rows,
        "kpi_counted": sum(int(row.get("valid") or 0) for row in rows),
        "display_only": display_only,
        "display_only_rules": display_only_rules,
        "display_only_state": display_only_state,
        "store_count": len(rows),
    }


def load_rule_events(
    root: str, start: date, end: date, *, db_path: str | None = None
) -> tuple[list[dict[str, Any]], int, int]:
    events, unmatched, missing, _meta = prepare_events(
        root, start, end, use_llm=False, kpi_only=False, db_path=db_path
    )
    return events, unmatched, missing


def prepare_events(
    root: str,
    start: date,
    end: date,
    *,
    use_llm: bool | None = None,
    kpi_only: bool = True,
    db_path: str | None = None,
) -> tuple[list[dict[str, Any]], int, int, dict[str, Any]]:
    events, unmatched, missing_message = _classified_events(
        root, start, end, kpi_only=kpi_only, db_path=db_path
    )
    pending = _pending_messages(events)
    verdicts = cache_get(root, pending)
    available = llm_configured(root)
    if use_llm is None:
        use_llm = available
    if use_llm:
        apply_verdicts(events, verdicts)
    meta = {
        "llm_on": bool(use_llm),
        "llm_available": available,
        "llm_cached": sum(1 for text in pending if text in verdicts),
        "llm_pending": len(pending),
        "llm_job": review_status(root, start, end),
    }
    return events, unmatched, missing_message, meta


def store_detail(
    root: str,
    store: str,
    start: date,
    end: date,
    *,
    use_llm: bool | None = None,
    db_path: str | None = None,
) -> dict[str, Any]:
    report = build_report(root, start, end, use_llm=use_llm, db_path=db_path)
    row = next((item for item in report["stores"] if item["name"] == store), None)
    events, _, _, _ = prepare_events(
        root, start, end, use_llm=report["llm_on"], db_path=db_path
    )
    names = {store}
    shared_from: set[str] = set()
    target = MERGE_MAP.get(store)
    if row and row.get("kind") == "merge" and target:
        names.add(target)
        shared_from.add(target)
    counted: list[dict[str, Any]] = []
    excluded: list[dict[str, Any]] = []
    for ev in events:
        if (ev.get("store") or "") not in names:
            continue
        item = {
            "created_at": ev.get("created_at") or "",
            "room_id": ev.get("room_id") or "",
            "room_name": mask_sensitive_text(ev.get("room_name") or "未命名客户群"),
            "msg_id": ev.get("msg_id") or "",
            "rule_id": ev.get("rule_id") or "",
            "rule_name": ev.get("rule_name") or "",
            "reason": mask_sensitive_text(ev.get("reason") or ""),
            "message": mask_sensitive_text(ev.get("msg") or ""),
            "shared": (ev.get("store") or "") in shared_from,
        }
        if item["reason"]:
            excluded.append(item)
        else:
            counted.append(item)
    return {
        "store": row,
        "name": store,
        "counted": counted,
        "excluded": excluded,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "missing_message": report["missing_message"],
        "llm_on": report["llm_on"],
        "llm_available": report["llm_available"],
        "llm_cached": report["llm_cached"],
        "llm_pending": report["llm_pending"],
    }


def _sort_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    def key(row: dict[str, Any]):
        if row.get("rank") is None:
            return (1, 0, 0.0, row.get("name") or "")
        return (0, int(row["rank"]), float(row.get("rate") or 0), row.get("name") or "")

    return sorted(rows, key=key)


def _score_from_events(
    root: str, events: list[dict[str, Any]], *, db_path: str | None = None
) -> list[dict[str, Any]]:
    counts: dict[str, dict[str, int]] = {}
    for ev in events:
        name = (ev.get("store") or "").strip()
        if not name:
            continue
        bucket = counts.setdefault(name, {"raw": 0, "valid": 0, "llm_excluded": 0})
        bucket["raw"] += 1
        reason = ev.get("reason") or ""
        if reason.startswith(("LLM复核剔除", "复核剔除")):
            bucket["llm_excluded"] += 1
        elif not reason:
            bucket["valid"] += 1

    directory = _store_directory(root, db_path=db_path)
    inputs: list[StoreInput] = []
    seen: set[str] = set()
    for name, info in directory.items():
        bucket = counts.get(name) or {"raw": 0, "valid": 0, "llm_excluded": 0}
        inputs.append(
            StoreInput(
                name=name,
                theater=info["theater"],
                group_count=info["group_count"],
                robot_group_count=info["robot_group_count"],
                raw=bucket["raw"],
                valid=bucket["valid"],
                in_scrm=True,
            )
        )
        seen.add(name)
    for name, bucket in counts.items():
        if name in seen:
            continue
        inputs.append(
            StoreInput(
                name=name,
                raw=bucket["raw"],
                valid=bucket["valid"],
                in_scrm=False,
            )
        )
        seen.add(name)
    for src, dst in MERGE_MAP.items():
        if src not in seen and dst in seen:
            inputs.append(StoreInput(name=src, in_scrm=False))
    scored = score_stores(inputs)
    for row in scored:
        excluded = int(counts.get(row["name"], {}).get("llm_excluded", 0))
        if row["kind"] == "merge":
            target = MERGE_MAP.get(row["name"])
            excluded += int(counts.get(target, {}).get("llm_excluded", 0))
        row["llm_excluded"] = excluded
    return scored


def _pending_messages(events: list[dict[str, Any]]) -> list[str]:
    seen: set[str] = set()
    texts: list[str] = []
    for event in events:
        if event.get("reason"):
            continue
        msg = event.get("msg")
        if not isinstance(msg, str):
            continue
        text = msg.strip()
        if not text or text in seen:
            continue
        seen.add(text)
        texts.append(text)
    return texts


def _store_directory(root: str, *, db_path: str | None = None) -> dict[str, dict[str, Any]]:
    conn = _open(root, db_path=db_path)
    if conn is None:
        return {}
    try:
        stats: dict[str, dict[str, Any]] = {}
        for row in conn.execute("SELECT store, theater, in_robot FROM chat_store"):
            name = (row["store"] or "").strip()
            if not name:
                continue
            item = stats.setdefault(
                name,
                {"group_count": 0, "robot_group_count": 0, "theaters": {}},
            )
            item["group_count"] += 1
            if row["in_robot"]:
                item["robot_group_count"] += 1
            theater = (row["theater"] or "").strip()
            if theater:
                item["theaters"][theater] = item["theaters"].get(theater, 0) + 1
        for item in stats.values():
            theaters = item.pop("theaters")
            item["theater"] = max(theaters, key=theaters.get) if theaters else ""
        return stats
    finally:
        conn.close()


def _classified_events(
    root: str,
    start: date,
    end: date,
    *,
    kpi_only: bool = True,
    db_path: str | None = None,
) -> tuple[list[dict[str, Any]], int, int]:
    """kpi_only=True（评分/KPI/导出）时只取 counts_for_kpi=1 的规则命中；超时机器人浏览页用 False。"""
    skip: set[str] = set()
    if kpi_only:
        from timeout_algo import non_kpi_rules
        skip = non_kpi_rules(root, db_path=db_path)[0]
    conn = _open(root, db_path=db_path)
    if conn is None:
        return [], 0, 0
    try:
        end_excl = (end + timedelta(days=1)).isoformat() + " 00:00:00"
        start_sql = start.isoformat() + " 00:00:00"
        db_rows = conn.execute(
            """
            SELECT msg_id, rule_id, rule_name, room_id, room_name, store, theater, created_at, content
            FROM timeout_event
            WHERE created_at >= ? AND created_at < ?
            ORDER BY created_at, room_name, msg_id, rule_id
            """,
            (start_sql, end_excl),
        ).fetchall()
    finally:
        conn.close()

    messages: dict[str, str] = {}  # 正文来自会话存档（timeout_event.content）；Excel 导入已停用
    pending: list[dict[str, Any]] = []
    missing = 0
    unmatched = 0
    for row in db_rows:
        if row["rule_id"] in skip:
            continue
        msg = row["content"] if row["content"] else messages.get(row["msg_id"])
        if msg is None:
            missing += 1
        if not (row["store"] or "").strip():
            unmatched += 1
        pending.append(
            {
                "msg_id": row["msg_id"],
                "rule_id": row["rule_id"],
                "rule_name": row["rule_name"] or "",
                "room_id": row["room_id"] or "",
                "room": (row["room_name"] or row["room_id"] or ""),
                "room_name": (row["room_name"] or "").strip(),
                "store": (row["store"] or "").strip(),
                "theater": row["theater"] or "",
                "t": row["created_at"],
                "created_at": row["created_at"],
                "msg": msg,
            }
        )
    return classify_events(pending), unmatched, missing


def _message_index(root: str) -> dict[str, str]:
    folder = os.path.join(root, "input_file")
    if not os.path.isdir(folder):
        return {}
    index: dict[str, str] = {}
    try:
        import pandas as pd
    except ImportError:
        log.warning("未安装 pandas，无法从 Excel 对照超时消息")
        return {}
    for name in sorted(os.listdir(folder)):
        if name.startswith("~$") or not name.lower().endswith((".xlsx", ".xls")):
            continue
        path = os.path.join(folder, name)
        try:
            frame = pd.read_excel(path)
        except Exception:
            log.warning("读取超时 Excel 失败：%s", name, exc_info=True)
            continue
        frame.columns = [str(col or "").strip().replace(" ", "") for col in frame.columns]
        if "超时消息" not in frame.columns:
            continue
        for rec in frame.to_dict(orient="records"):
            chat_type = _cell(rec, "会话类型")
            if chat_type and chat_type != "外部群聊":
                continue
            moment = _parse_trigger_time(rec.get("触发时间"))
            if moment is None:
                continue
            room = _cell(rec, "所在会话") or "未知群聊"
            content = _cell(rec, "超时消息")
            created_at = moment.strftime("%Y-%m-%d %H:%M:%S")
            index[_msg_id(created_at, room, content)] = content.strip()
    return index


def _open(root: str, *, db_path: str | None = None):
    path = db_path or os.path.join(root, "timeout.db")
    if not os.path.isfile(path):
        return None
    try:
        return connect(path)
    except sqlite3.OperationalError as exc:
        if not is_readonly_open_error(exc):
            raise
        return connect_ro(path)
