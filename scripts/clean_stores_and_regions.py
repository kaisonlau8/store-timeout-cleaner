#!/usr/bin/env python3
"""幂等清洗脚本：依据 m-hero-groups 导出快照，将 timeout.db 与 data.json 清洗为 110 家标准门店 + 6 大售后区域。

安全措施：
1. 清洗前自动备份 timeout.db 与 data.json（至 --backup-dir 或同目录 .backups/）；
2. 自动把 chat_store 原有 store 保留到 raw_store 列，防止后续 m-hero-groups 同步丢失原始 SCRM 门店；
3. 同步清洗 chat_store 与 timeout_event 的 store / theater 字段；
4. 按清洗后的 chat_store 重建 data.json（保留原有 summary.robots 等元信息）。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import sys
import tempfile
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import groups_client  # noqa: E402
import timeout_store  # noqa: E402


def _extract_raw_from_dept(dept: str | None) -> str:
    if not dept:
        return ""
    for part in reversed([p.strip() for p in str(dept).split("/") if p.strip()]):
        if part.startswith("猛士"):
            return part
    return ""


def _parse_month(create_time: str | None) -> str:
    s = str(create_time or "").strip()
    if len(s) >= 7 and s[4] == "-":
        return s[:7]
    return ""


def _build_dataset_stats(rows: list[dict[str, Any]]) -> dict[str, Any]:
    counts: Counter[str] = Counter()
    for r in rows:
        st = (r.get("store") or "").strip()
        if st:
            counts[st] += 1
    return {
        "group_count": sum(counts.values()),
        "store_count": len(counts),
        "store_stats": dict(sorted(counts.items(), key=lambda x: (-x[1], x[0]))),
    }


def rebuild_data_json(conn: sqlite3.Connection, data_path: Path) -> dict[str, Any]:
    existing: dict[str, Any] = {}
    if data_path.is_file():
        try:
            existing = json.loads(data_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            existing = {}

    all_rows = [
        dict(r)
        for r in conn.execute("SELECT room_id, store, theater, create_time, in_robot FROM chat_store")
    ]
    filter_rows = [r for r in all_rows if r.get("in_robot")]

    after_may1_all = [r for r in all_rows if (r.get("create_time") or "") >= "2026-05-01"]
    after_may1_flt = [r for r in filter_rows if (r.get("create_time") or "") >= "2026-05-01"]

    by_month_all: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_month_flt: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in all_rows:
        if not (r.get("store") or "").strip():
            continue
        m = _parse_month(r.get("create_time"))
        if m:
            by_month_all[m].append(r)
            if r.get("in_robot"):
                by_month_flt[m].append(r)

    months = sorted(set(by_month_all.keys()) | set(by_month_flt.keys()))
    years = sorted({m.split("-")[0] for m in months})
    monthly_data = {
        m: {
            "all": _build_dataset_stats(by_month_all.get(m, [])),
            "filter": _build_dataset_stats(by_month_flt.get(m, [])),
        }
        for m in months
    }

    old_summary = existing.get("summary") or {}
    all_valid = sum(1 for r in all_rows if (r.get("store") or "").strip())
    flt_valid = sum(1 for r in filter_rows if (r.get("store") or "").strip())
    summary = {
        **old_summary,
        "source": old_summary.get("source") or "scrm",
        "all_total": len(all_rows),
        "all_valid": all_valid,
        "all_invalid": len(all_rows) - all_valid,
        "filter_total": len(filter_rows),
        "filter_valid": flt_valid,
        "filter_invalid": len(filter_rows) - flt_valid,
    }
    payload = {
        **existing,
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "summary": summary,
        "stats": {
            "national": {
                "all": _build_dataset_stats(all_rows),
                "filter": _build_dataset_stats(filter_rows),
            },
            "after_may1": {
                "all": _build_dataset_stats(after_may1_all),
                "filter": _build_dataset_stats(after_may1_flt),
            },
            "monthly": {
                "months": months,
                "years": years,
                "data": monthly_data,
            },
        },
    }
    fd, tmp = tempfile.mkstemp(prefix=".data.json-", dir=str(data_path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, data_path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return payload


def clean_database(
    db_path: Path,
    *,
    groups_export: Path | None = None,
    data_json_path: Path | None = None,
    backup_dir: Path | None = None,
    dry_run: bool = False,
    force_rebuild_data: bool = False,
) -> dict[str, Any]:
    if groups_export is not None:
        os.environ["MHERO_GROUPS_EXPORT_PATH"] = str(groups_export)
        groups_client.reset_cache()

    if not groups_client.is_available():
        raise RuntimeError("未找到可用的 store_groups.json，无法执行清洗（请设置 --groups-export 或 MHERO_GROUPS_EXPORT_PATH）")

    if not dry_run and backup_dir is not None:
        backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        if db_path.is_file():
            shutil.copy2(db_path, backup_dir / f"timeout.db.{stamp}.bak")
        if data_json_path and data_json_path.is_file():
            shutil.copy2(data_json_path, backup_dir / f"data.json.{stamp}.bak")

    conn = timeout_store.connect(str(db_path))
    try:
        chat_rows = list(
            conn.execute("SELECT room_id, store, raw_store, theater, owner_dept FROM chat_store")
        )
        chat_updates: list[tuple[str, str, str, str]] = []
        cleaned_by_room: dict[str, tuple[str, str]] = {}
        chat_assigned = 0
        chat_unassigned = 0
        stores_after: set[str] = set()
        regions_after: set[str] = set()

        for r in chat_rows:
            rid = str(r["room_id"] or "").strip()
            old_store = str(r["store"] or "")
            old_raw_store = str(r["raw_store"] or "")
            old_region = str(r["theater"] or "")
            raw_store = (
                old_raw_store.strip()
                or old_store.strip()
                or _extract_raw_from_dept(r["owner_dept"])
            )
            c_store, c_region = groups_client.resolve_group(rid, raw_store, old_region)
            new_store = c_store or ""
            new_region = c_region or ""
            cleaned_by_room[rid] = (new_store, new_region)
            if new_store:
                chat_assigned += 1
                stores_after.add(new_store)
            else:
                chat_unassigned += 1
            if new_region:
                regions_after.add(new_region)
            if new_store != old_store or raw_store != old_raw_store or new_region != old_region:
                chat_updates.append((new_store, raw_store, new_region, rid))

        event_rows = list(
            conn.execute("SELECT msg_id, rule_id, room_id, store, theater FROM timeout_event")
        )
        event_updates: list[tuple[str, str, str, str]] = []
        ev_assigned = 0
        ev_unassigned = 0
        for r in event_rows:
            rid = str(r["room_id"] or "").strip()
            if rid and rid in cleaned_by_room:
                new_store, new_region = cleaned_by_room[rid]
            else:
                c_store, c_region = groups_client.resolve_group(rid, r["store"], r["theater"])
                new_store, new_region = c_store or "", c_region or ""
            if new_store:
                ev_assigned += 1
            else:
                ev_unassigned += 1
            if new_store != (r["store"] or "") or new_region != (r["theater"] or ""):
                event_updates.append((new_store, new_region, r["msg_id"], r["rule_id"]))

        data_rebuilt = False
        if not dry_run:
            if chat_updates or event_updates:
                with conn:
                    if chat_updates:
                        conn.executemany(
                            "UPDATE chat_store SET store = ?, raw_store = ?, theater = ? WHERE room_id = ?",
                            chat_updates,
                        )
                    if event_updates:
                        conn.executemany(
                            "UPDATE timeout_event SET store = ?, theater = ? WHERE msg_id = ? AND rule_id = ?",
                            event_updates,
                        )
            if data_json_path is not None:
                need_rebuild = force_rebuild_data or bool(chat_updates) or not data_json_path.is_file()
                if not need_rebuild and groups_export is not None:
                    try:
                        need_rebuild = data_json_path.stat().st_mtime_ns < groups_export.stat().st_mtime_ns
                    except OSError:
                        need_rebuild = True
                if need_rebuild:
                    rebuild_data_json(conn, data_json_path)
                    data_rebuilt = True

        return {
            "dry_run": dry_run,
            "chat_total": len(chat_rows),
            "chat_updated": len(chat_updates),
            "chat_assigned": chat_assigned,
            "chat_unassigned": chat_unassigned,
            "distinct_stores_after": len(stores_after),
            "regions_after": sorted(regions_after),
            "events_total": len(event_rows),
            "events_updated": len(event_updates),
            "events_assigned": ev_assigned,
            "events_unassigned": ev_unassigned,
            "data_rebuilt": data_rebuilt,
        }
    finally:
        conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="依据 m-hero-groups 清洗超时系统门店与售后区域")
    parser.add_argument("--db", default=str(ROOT / "timeout.db"), help="timeout.db 路径")
    parser.add_argument("--data-json", default=str(ROOT / "data.json"), help="data.json 路径")
    parser.add_argument("--groups-export", default=None, help="store_groups.json 路径")
    parser.add_argument("--backup-dir", default=str(ROOT / ".backups"), help="备份目录")
    parser.add_argument("--dry-run", action="store_true", help="仅预演统计，不落盘修改")
    args = parser.parse_args()

    res = clean_database(
        Path(args.db),
        groups_export=Path(args.groups_export) if args.groups_export else None,
        data_json_path=Path(args.data_json) if args.data_json else None,
        backup_dir=Path(args.backup_dir) if args.backup_dir else None,
        dry_run=args.dry_run,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
