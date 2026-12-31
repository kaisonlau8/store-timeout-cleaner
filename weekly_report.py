"""拉群周报：纯函数统计、本地 Excel/简报与 CLI（默认 dry-run）。"""

from __future__ import annotations

import argparse
import inspect
import json
import logging
import os
import re
import sqlite3
from datetime import date, datetime, time, timedelta
from pathlib import Path
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from openpyxl import Workbook
from openpyxl.styles import Font

from feishu_client import send_chat_card, send_chat_text
import groups_client
from privacy_mask import mask_sensitive_text
from weekly_report_state import atomic_write, load_state, report_lock, save_state

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent
REPORT_DIR = ROOT / "data" / "weekly_reports"
REPORT_FILENAME_RE = re.compile(r"\d{4}-\d{2}-\d{2}_weekly\.xlsx")
SHANGHAI = ZoneInfo("Asia/Shanghai")
DEFAULT_PUBLIC_BASE_URL = "https://sso-after-sales.m-hero.com"
WEEKLY_REPORT_ACTION_LABEL = "查看拉群周报"
TIMEOUT_STATS_ACTION_LABEL = "查看超时提醒统计"
COVERAGE_HOME_ACTION_LABEL = "查看企业微信管理"
METRIC_KEYS = ("new_groups", "robot_rooms_added", "renamed_groups", "updated_groups", "in_robot_updated")
MIN_TIMEOUT_MINUTES = 30  # 周报主数字只计 timeout_rule.chat_time_out >= 30
# 简报必须逐条列出的标准售后区域（含 0）；数据中多出的区域会追加在后。
STANDARD_THEATERS = (
    "华中区",
    "华南区",
    "西南区",
    "华东区",
    "西北区",
    "华北区",
    "未归属区域",
)
# 飞书简报不展示、不计入合计的区域（Excel 仍可保留）。
BRIEF_EXCLUDED_THEATERS = frozenset({"大客户大区", "未归属区域", "未归属战区"})
BRIEF_THEATERS = tuple(name for name in STANDARD_THEATERS if name not in BRIEF_EXCLUDED_THEATERS)
THEATER_ALIASES = {
    "未知": "未归属区域",
    "未知战区": "未归属区域",
    "未归属战区": "未归属区域",
    "武汉特区": "华中区",
    "华中战区": "华中区",
    "华中1区": "华中区",
    "华中2区": "华中区",
    "华中": "华中区",
    "华南战区": "华南区",
    "华南": "华南区",
    "西南战区": "西南区",
    "西南": "西南区",
    "华东战区": "华东区",
    "华东": "华东区",
    "西北战区": "西北区",
    "西北": "西北区",
    "华北战区": "华北区",
    "华北": "华北区",
    "东北战区": "华北区",
}


def parse_time(value):
    try:
        parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    except (ValueError, TypeError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=SHANGHAI)
    return parsed.astimezone(SHANGHAI)


def week_bounds(week):
    monday = date.fromisoformat(str(week))
    if monday.weekday() != 0:
        raise ValueError("--week 必须是周一 YYYY-MM-DD")
    start = datetime.combine(monday, time.min, SHANGHAI)
    return start, start + timedelta(days=7)


def previous_week_start(today=None):
    today = today or datetime.now(SHANGHAI).date()
    return today - timedelta(days=today.weekday() + 7)


def load_config(path=None):
    cfg = json.loads((ROOT / "weekly_report.json").read_text(encoding="utf-8"))
    if path is not None:
        extra = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(extra, dict):
            raise ValueError("周报配置必须为对象")
        cfg.update(extra)
    cfg["metrics_path"] = os.environ.get("STC_METRICS_PATH") or cfg["metrics_path"] or "~/m-hero-run/cron-logs/scrm-tier-metrics.jsonl"
    cfg["link_base"] = os.environ.get("STC_LINK_BASE") or cfg["link_base"]
    for key in ("enabled", "dry_run"):
        if type(cfg[key]) is not bool:
            raise ValueError(f"{key} 必须是布尔值")
    for key, upper in (("weekday", 7), ("hour", 24), ("minute", 60)):
        if type(cfg[key]) is not int or not 0 <= cfg[key] < upper:
            raise ValueError(f"非法周报时间：{key}")
    current = cfg["hour"] * 60 + cfg["minute"]
    for center in (0, 510, 540, 570, 720):
        diff = abs(current - center)
        if min(diff, 1440 - diff) <= 5:
            raise ValueError("周报时间必须避开 00:00/08:30/09:00/09:30/12:00 ±5 分钟")
    if type(cfg["sending_timeout_seconds"]) not in (int, float) or not 0 < cfg["sending_timeout_seconds"] < float("inf"):
        raise ValueError("sending_timeout_seconds 必须是有限正数")
    for key in ("chat_id", "link_base", "metrics_path", "state_path"):
        if not isinstance(cfg[key], str):
            raise ValueError(f"{key} 必须是字符串")
    if not cfg["state_path"].strip() or not cfg["chat_id"].strip():
        raise ValueError("state_path / chat_id 不能为空")
    return cfg


def _robot(row):
    return row.get("in_robot") in (1, "1", True)


def _coverage(rows):
    total = len(rows)
    robots = sum(_robot(row) for row in rows)
    return {
        "groups": total, "robot_groups": robots, "coverage_rate": robots / total if total else 0,
        "stores": len({str(row.get("store") or "").strip() for row in rows} - {""}),
        "robot_stores": len({str(row.get("store") or "").strip() for row in rows if _robot(row)} - {""}),
    }



def _event_minutes(row):
    """解析超时分钟：优先 chat_time_out / minutes；否则从规则名提取；无法确认视为 0。"""
    for key in ("chat_time_out", "minutes"):
        value = row.get(key)
        if value is None or value == "":
            continue
        try:
            return int(value)
        except (TypeError, ValueError):
            continue
    name = str(row.get("rule_name") or "")
    match = re.search(r"(\d+)\s*分钟", name)
    if match:
        return int(match.group(1))
    return 0


def build_weekly_report(week_start, chat_store, metrics, timeout_events=None, timeout_summary=None):
    """不读磁盘/网络、不修改输入。半开周区间；覆盖为当前输入快照，非历史重建。"""
    start, stop = week_bounds(week_start)

    def within(value):
        at = parse_time(value)
        return at is not None and start <= at < stop

    new = [dict(row) for row in chat_store if within(row.get("create_time"))]
    new.sort(key=lambda row: (parse_time(row["create_time"]), str(row.get("room_id") or "")))
    theaters = []
    for name in sorted({_canon_theater(row.get("theater")) for row in chat_store}):
        rows = [row for row in chat_store if _canon_theater(row.get("theater")) == name]
        weekly = [row for row in rows if within(row.get("create_time"))]
        theaters.append({"theater": name, **_coverage(rows), "new_groups": len(weekly),
                         "new_robot_groups": sum(_robot(row) for row in weekly),
                         "new_no_robot_groups": sum(not _robot(row) for row in weekly)})
    runs = []
    for row in metrics:
        if row.get("tier") != "groups" or not within(row.get("start")):
            continue
        counts = row.get("counts") or {}
        runs.append({"start": parse_time(row["start"]).isoformat(), "status": row.get("status", ""),
                     **{key: int(counts.get(key, counts.get("groups_updated", 0) if key == "updated_groups" else 0) or 0)
                        for key in METRIC_KEYS}, "counts": dict(counts)})
    runs.sort(key=lambda row: row["start"])
    sync = {key: sum(row[key] for row in runs) for key in METRIC_KEYS}
    sync.update({"runs": len(runs), "failures": sum(row["status"] != "success" for row in runs),
                 "opening_counts": dict(runs[0]["counts"]) if runs else None,
                 "closing_counts": dict(runs[-1]["counts"]) if runs else None})
    timeout = None
    if timeout_summary is not None:
        # 调用方须已按 >=MIN_TIMEOUT_MINUTES 过滤；此处再校验声明的分钟阈值。
        declared = timeout_summary.get("min_minutes", MIN_TIMEOUT_MINUTES)
        if int(declared) < MIN_TIMEOUT_MINUTES:
            raise ValueError(f"超时汇总 min_minutes 必须 >= {MIN_TIMEOUT_MINUTES}")
        event_counts = dict(timeout_summary["by_theater"])
        valid_counts = dict(timeout_summary.get("valid_by_theater") or [])
        timeout = {"events": int(timeout_summary["events"]), "valid": int(timeout_summary["valid"]),
                   "min_minutes": MIN_TIMEOUT_MINUTES, "filter": timeout_summary.get("filter")
                   or f"timeout_rule.chat_time_out>={MIN_TIMEOUT_MINUTES}",
                   "by_theater": [{"theater": name, "events": int(event_counts.get(name, 0)),
                                   "valid": int(valid_counts.get(name, 0))}
                                  for name in sorted(set(event_counts) | set(valid_counts))],
                   "by_store": list(timeout_summary.get("by_store") or [])}
        if (sum(row["events"] for row in timeout["by_theater"]) != timeout["events"]
                or sum(row["valid"] for row in timeout["by_theater"]) != timeout["valid"]
                or any(not 0 <= row["valid"] <= row["events"] for row in timeout["by_theater"])):
            raise ValueError("超时汇总总计与售后区域数据不一致")
    elif timeout_events is not None:
        counts = {}
        store_counts = {}
        for row in timeout_events:
            if not within(row.get("created_at")):
                continue
            if _event_minutes(row) < MIN_TIMEOUT_MINUTES:
                continue
            name = _canon_theater(row.get("theater"))
            is_valid = not bool(str(row.get("exclude_reason") or "").strip())
            item = counts.setdefault(name, {"theater": name, "events": 0, "valid": 0})
            item["events"] += 1
            item["valid"] += is_valid
            store_name = str(row.get("store") or "").strip()
            if store_name:
                st_item = store_counts.setdefault(
                    store_name, {"store": store_name, "theater": name, "events": 0, "valid": 0}
                )
                st_item["events"] += 1
                st_item["valid"] += is_valid
        timeout = {"events": sum(row["events"] for row in counts.values()),
                   "valid": sum(row["valid"] for row in counts.values()),
                   "min_minutes": MIN_TIMEOUT_MINUTES,
                   "filter": f"timeout_rule.chat_time_out>={MIN_TIMEOUT_MINUTES} (或事件 chat_time_out/minutes)",
                   "by_theater": [counts[name] for name in sorted(counts)],
                   "by_store": [store_counts[name] for name in sorted(store_counts)]}
    return {
        "week_start": start.date().isoformat(), "week_end": (stop - timedelta(days=1)).date().isoformat(),
        "coverage": _coverage(chat_store), "new_groups": new,
        "new_robot_groups": sum(_robot(row) for row in new),
        "new_no_robot_groups": sum(not _robot(row) for row in new),
        "theaters": theaters, "sync": sync, "sync_runs": runs, "timeout": timeout,
        "invalid_create_times": sum(parse_time(row.get("create_time")) is None for row in chat_store),
    }


def _canon_theater(name):
    name = str(name or "").strip() or "未归属区域"
    return THEATER_ALIASES.get(name, name)


def _theater_order(names, *, for_brief=False):
    """标准战区固定顺序在前，其余按名称排在后。简报可排除大客户/未归属。"""
    base = BRIEF_THEATERS if for_brief else STANDARD_THEATERS
    excluded = BRIEF_EXCLUDED_THEATERS if for_brief else frozenset()
    seen = set()
    ordered = []
    for name in base:
        if name in names and name not in seen:
            ordered.append(name)
            seen.add(name)
    for name in sorted(names):
        if name in excluded or name in seen:
            continue
        ordered.append(name)
        seen.add(name)
    return ordered


def render_brief(report, download_url=None):
    """飞书简报正文（不含下载链接；下载走卡片按钮）。不统计大客户大区/未归属。"""
    by_new = {}
    for row in report.get("theaters") or []:
        name = _canon_theater(row.get("theater"))
        if name in BRIEF_EXCLUDED_THEATERS:
            continue
        by_new[name] = row
    # 全国新建合计：只计简报战区（从明细群回算，避免战区表缺行）
    new_n = robot_n = 0
    for row in report.get("new_groups") or []:
        name = _canon_theater(row.get("theater"))
        if name in BRIEF_EXCLUDED_THEATERS:
            continue
        new_n += 1
        robot_n += int(_robot(row))
    no_robot_n = new_n - robot_n

    t = report["timeout"]
    by_timeout = {}
    if t is not None:
        for row in t.get("by_theater") or []:
            name = _canon_theater(row.get("theater"))
            if name in BRIEF_EXCLUDED_THEATERS:
                continue
            prev = by_timeout.get(name)
            if prev is None:
                by_timeout[name] = {"theater": name, "events": int(row.get("events") or 0),
                                    "valid": int(row.get("valid") or 0)}
            else:
                prev["events"] += int(row.get("events") or 0)
                prev["valid"] += int(row.get("valid") or 0)

    theater_names = _theater_order(set(BRIEF_THEATERS) | set(by_new) | set(by_timeout), for_brief=True)

    lines = [
        f"拉群覆盖周报｜{report['week_start']} ~ {report['week_end']}（北京时间）",
        f"本周新建客户群 {new_n} 个，其中已拉机器人 {robot_n}、未拉 {no_robot_n}。各售后区域新建情况：",
    ]
    for name in theater_names:
        row = by_new.get(name) or {}
        n = int(row.get("new_groups") or 0)
        rob = int(row.get("new_robot_groups") or 0)
        lines.append(f"{name}：新建{n}（已拉{rob}/未拉{n - rob}）。")

    if t is None:
        lines.append("本周≥30分钟超时：未提供数据。")
    else:
        valid_total = sum(int((by_timeout.get(name) or {}).get("valid") or 0) for name in theater_names)
        lines.append(f"本周≥30分钟超时有效触发 {valid_total} 条。")
        valid_lines = []
        for name in theater_names:
            valid = int((by_timeout.get(name) or {}).get("valid") or 0)
            if valid <= 0:
                continue
            valid_lines.append(f"{name}：有效{valid}。")
        if valid_lines:
            lines.append("各售后区域有效触发：")
            lines.extend(valid_lines)

    if report["invalid_create_times"]:
        lines.append(f"创建时间缺失或无效 {report['invalid_create_times']} 群，未计入本周新建。")
    # download_url 仅用于卡片按钮，不写入简报正文
    return mask_sensitive_text("\n".join(lines))


def public_base_url() -> str:
    """获取对外公网 SSO 网关根地址（优先读 MHERO_PUBLIC_BASE_URL，默认 https://sso-after-sales.m-hero.com）。"""
    try:
        from mhero_auth.heroclaw import public_base_url as _hc_public_base_url

        return _hc_public_base_url()
    except Exception:
        raw = str(os.environ.get("MHERO_PUBLIC_BASE_URL") or DEFAULT_PUBLIC_BASE_URL).strip()
        return (raw or DEFAULT_PUBLIC_BASE_URL).rstrip("/")


def build_weekly_reports_url(filename: str = "") -> str:
    base = f"{public_base_url()}/timeout/weekly-reports"
    fname = str(filename or "").strip().lstrip("/")
    return f"{base}/{fname}" if fname else base


def build_timeout_stats_url(*, theater: str = "", store: str = "", start: str = "", end: str = "") -> str:
    base = f"{public_base_url()}/timeout/timeout"
    params: list[tuple[str, str]] = []
    th = str(theater or "").strip()
    if th and th not in ("未归属区域", "未归属战区", "未知"):
        params.append(("theater", th))
    st = str(store or "").strip()
    if st:
        params.append(("q", st))
    s_date = str(start or "").strip()
    if s_date:
        params.append(("start", s_date))
    e_date = str(end or "").strip()
    if e_date:
        params.append(("end", e_date))
    return f"{base}?{urlencode(params)}" if params else base


def build_coverage_home_url(*, theater: str = "", store: str = "") -> str:
    base = f"{public_base_url()}/timeout/"
    params: list[tuple[str, str]] = []
    th = str(theater or "").strip()
    if th and th not in ("未归属区域", "未归属战区", "未知"):
        params.append(("theater", th))
    st = str(store or "").strip()
    if st:
        params.append(("q", st))
    return f"{base}?{urlencode(params)}" if params else base


def build_store_detail_url(store_code: str = "", *, store_name: str = "") -> str:
    """构造单店详情页公网链接（优先 /timeout/stores/<store_code>，缺失编码时回退 /timeout/store/<store_name>）。"""
    from urllib.parse import quote as _url_quote

    code = str(store_code or "").strip().upper()
    sname = str(store_name or "").strip()
    if not code and sname:
        try:
            import groups_client

            code = str(groups_client.resolve_store_code(sname) or "").strip().upper()
        except Exception:
            code = ""
    if code:
        return f"{public_base_url()}/timeout/stores/{_url_quote(code, safe='')}"
    if sname:
        return f"{public_base_url()}/timeout/store/{_url_quote(sname, safe='')}"
    return build_coverage_home_url()


def build_store_alert_buttons(store_code: str = "", *, store_name: str = "") -> list[dict[str, str]]:
    """单店超时/跟进提醒卡片结构化按钮：[查看本店详情](primary) + [查看超时统计](default)。"""
    return [
        {
            "label": "查看本店详情",
            "url": build_store_detail_url(store_code, store_name=store_name),
            "type": "primary",
        },
        {
            "label": "查看超时统计",
            "url": build_timeout_stats_url(),
            "type": "default",
        },
    ]


def build_weekly_summary_buttons(*, download_url: str = "") -> list[dict[str, str]]:
    """区域/汇总周报提醒卡片结构化按钮：[查看超时统计](primary) + [前往企业微信管理](default)（可选附带下载明细）。"""
    btns = [
        {
            "label": "查看超时统计",
            "url": build_timeout_stats_url(),
            "type": "primary",
        },
        {
            "label": "前往企业微信管理",
            "url": build_coverage_home_url(),
            "type": "default",
        },
    ]
    dl = str(download_url or "").strip()
    if dl:
        btns.append({"label": "下载明细", "url": dl, "type": "default"})
    return btns


def _make_buttons_client(buttons: list[dict[str, str]]):
    """返回为 dispatch_rule_to_recipients 自动附加结构化 buttons 与多按钮卡片动作区的 HeroClawClient 包装。"""
    from mhero_auth.heroclaw import HeroClawClient, build_card_action_blocks, normalize_card_buttons

    norm_btns = normalize_card_buttons(buttons)

    class _CleanerButtonsHeroClawClient(HeroClawClient):
        def send(self, **kwargs):
            eff_buttons = kwargs.get("buttons") or norm_btns
            if eff_buttons:
                kwargs["buttons"] = eff_buttons
                card = kwargs.get("card")
                if isinstance(card, dict) and isinstance(card.get("elements"), list):
                    patched = {**card, "elements": list(card["elements"])}
                    elems = [e for e in patched["elements"] if not (isinstance(e, dict) and e.get("tag") == "action")]
                    blocks = build_card_action_blocks(eff_buttons, max_per_row=3)
                    if elems and isinstance(elems[-1], dict) and elems[-1].get("tag") == "note":
                        for b in reversed(blocks):
                            elems.insert(len(elems) - 1, b)
                    else:
                        elems.extend(blocks)
                    patched["elements"] = elems
                    kwargs["card"] = patched
            return super().send(**kwargs)

    return _CleanerButtonsHeroClawClient("cleaner")


def _resolve_weekly_download_url(link_base: str, filename: str) -> str:
    """构造单期周报明细下载公网链接，优先使用统一网关 MHERO_PUBLIC_BASE_URL 并避免旧 41box 域名与相对路径。"""
    fname = str(filename or "").strip().lstrip("/")
    if str(os.environ.get("MHERO_PUBLIC_BASE_URL") or "").strip():
        return build_weekly_reports_url(fname)
    raw = str(link_base or "").strip().rstrip("/")
    if raw.startswith(("http://", "https://")) and ".41box.com" not in raw.lower():
        return f"{raw}/weekly-reports/{fname}"
    return build_weekly_reports_url(fname)


def _is_group_assign_rule(rule) -> bool:
    """防御性拦截：绝不发送任何「指派未归属门店客户群 / 客户群归属」通知或待办。"""
    if not isinstance(rule, dict):
        return False
    try:
        from mhero_auth.heroclaw import is_removed_group_assign_rule

        if is_removed_group_assign_rule(rule):
            return True
    except Exception:
        pass
    rid = str(rule.get("id") or "").strip().lower()
    trig = str(rule.get("trigger_type") or "").strip().lower()
    if any(k in rid or k in trig for k in ("unassigned_group", "pending_group", "group_assign")):
        return True
    joined = " ".join(
        str(rule.get(k) or "")
        for k in ("name", "title_template", "body_template", "todo_summary_template")
    )
    if "客户群" in joined and any(k in joined for k in ("未归属", "待归属", "待指派", "归属指派", "指派门店")):
        return True
    return False


def _invoke_chat_sender(fn, chat_id, payload, *, action_url="", action_label="", event_type="", buttons=None):
    try:
        params = inspect.signature(fn).parameters
        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        accepts_kw = has_varkw or {
            "action_url",
            "action_label",
            "event_type",
        }.issubset(params.keys())
        accepts_buttons = has_varkw or "buttons" in params
    except (TypeError, ValueError):
        accepts_kw = False
        accepts_buttons = False
    if accepts_kw:
        extra = {"buttons": buttons} if (accepts_buttons and buttons is not None) else {}
        return fn(
            chat_id,
            payload,
            action_url=action_url,
            action_label=action_label,
            event_type=event_type,
            **extra,
        )
    return fn(chat_id, payload)


def build_weekly_card(brief, download_url, *, title=None, page_url=None, page_label=WEEKLY_REPORT_ACTION_LABEL):
    """飞书 interactive 卡片：正文 +「查看超时统计」「前往企业微信管理」「下载明细」交互按钮。"""
    if not download_url or not str(download_url).strip():
        raise ValueError("缺少明细下载 URL")
    title = title or "拉群覆盖周报"
    dl_url = str(download_url).strip()
    btns = build_weekly_summary_buttons(download_url=dl_url)
    actions = [
        {
            "tag": "button",
            "text": {"tag": "plain_text", "content": b["label"]},
            "type": b["type"],
            "url": b["url"],
            "multi_url": {
                "url": b["url"],
                "pc_url": b["url"],
                "android_url": b["url"],
                "ios_url": b["url"],
            },
        }
        for b in btns
    ]
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "template": "blue",
            "title": {"tag": "plain_text", "content": title},
        },
        "elements": [
            {
                "tag": "div",
                "text": {"tag": "lark_md", "content": brief},
            },
            {
                "tag": "action",
                "actions": actions,
            },
            {
                "tag": "note",
                "elements": [{"tag": "plain_text", "content": "猛士售后智能管理 · HeroClaw"}],
            },
        ],
    }


def write_weekly_excel(report, path):
    workbook = Workbook()
    workbook.remove(workbook.active)

    def sheet(name, headers, rows):
        ws = workbook.create_sheet(name)
        for values in [headers, *rows]:
            ws.append(values)
            for cell in ws[ws.max_row]:
                if isinstance(cell.value, str):
                    cell.data_type = "s"  # 外部文本绝不作为公式执行。
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = ws.dimensions
        for cell in ws[1]:
            cell.font = Font(bold=True)
        for column in ws.columns:
            ws.column_dimensions[column[0].column_letter].width = 24
        return ws

    sheet("本周新建群", ["room_id", "群名", "门店", "售后区域", "是否已拉机器人", "创建时间", "群主", "人数"], [
        [row.get("room_id", ""), mask_sensitive_text(row.get("group_name", "")), row.get("store", ""), row.get("theater", ""),
         "是" if _robot(row) else "否", row.get("create_time", ""), mask_sensitive_text(row.get("owner_name", "")), row.get("member_count", "")]
        for row in report["new_groups"]])
    coverage = sheet("售后区域覆盖", ["售后区域", "总群", "已拉机器人群", "覆盖率", "本周新建", "本周新建已拉", "本周新建未拉", "有群门店", "已拉机器人门店"], [
        [row[key] for key in ("theater", "groups", "robot_groups", "coverage_rate", "new_groups", "new_robot_groups", "new_no_robot_groups", "stores", "robot_stores")]
        for row in report["theaters"]])
    for row in coverage.iter_rows(min_row=2):
        row[3].number_format = "0.0%"
    sheet("同步运行", ["时间", "status", *METRIC_KEYS, "groups 快照", "失败次数"], [
        [row["start"], row["status"], *[row[key] for key in METRIC_KEYS], row["counts"].get("groups"), int(row["status"] != "success")]
        for row in report["sync_runs"]] + [
        ["汇总", "", *[report["sync"][key] for key in METRIC_KEYS], "", report["sync"]["failures"]]])
    sheet("超时事件", ["售后区域", "≥30分钟触发", "规则剔除后有效"], [
        [row["theater"], row["events"], row["valid"]] for row in (report["timeout"] or {}).get("by_theater", [])])
    sheet("口径说明", ["项目", "说明"], [
        ["周期（北京时间）", f"{report['week_start']} 00:00:00 ~ {report['week_end']} 23:59:59"],
        ["覆盖快照", "当前 chat_store，不是历史周日快照；门店按非空店名去重"],
        ["机器人指标", "本周新建已拉/未拉按 create_time + 当前 in_robot"],
        ["超时主数字", f"仅 timeout_rule.chat_time_out>={MIN_TIMEOUT_MINUTES}（或事件 minutes/chat_time_out）；不含 10 分钟规则"],
        ["同步首记录 counts", json.dumps(report["sync"]["opening_counts"], ensure_ascii=False)],
        ["同步末记录 counts", json.dumps(report["sync"]["closing_counts"], ensure_ascii=False)],
        ["来源", json.dumps(report.get("sources", {}), ensure_ascii=False)],
    ])
    try:
        atomic_write(path, workbook.save)
    finally:
        workbook.close()
    return Path(path)


def _load_json(path):
    return json.loads(Path(path).expanduser().read_text(encoding="utf-8"))


def _load_inputs(db_path, chat_store_json, metrics_path, timeout_summary_json):
    events = None
    rows = _load_json(chat_store_json) if chat_store_json else None
    # 显式快照模式不回读默认本地 DB，避免把两个时点的数据混在一起。
    if rows is None or db_path is not None:
        path = Path(db_path or os.environ.get("CLEANER_DB_PATH") or ROOT / "timeout.db").expanduser().resolve()
        with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as conn:
            conn.row_factory = sqlite3.Row
            if rows is None:
                rows = [dict(row) for row in conn.execute("SELECT * FROM chat_store")]
            if not timeout_summary_json and conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='timeout_event'").fetchone():
                event_cols = {r[1] for r in conn.execute("PRAGMA table_info(timeout_event)")}
                store_col = "e.store" if "store" in event_cols else "'' AS store"
                store_col_plain = "store" if "store" in event_cols else "'' AS store"
                has_rule = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='timeout_rule'"
                ).fetchone()
                room_col = "e.room_id" if "room_id" in event_cols else "'' AS room_id"
                room_col_plain = "room_id" if "room_id" in event_cols else "'' AS room_id"
                if has_rule:
                    events = [dict(row) for row in conn.execute(
                        f"SELECT e.created_at, {room_col}, {store_col}, e.theater, e.exclude_reason, e.rule_id, "
                        "r.rule_name, r.chat_time_out FROM timeout_event e "
                        "JOIN timeout_rule r ON r.rule_id = e.rule_id "
                        "WHERE r.chat_time_out >= ?",
                        (MIN_TIMEOUT_MINUTES,),
                    )]
                else:
                    # 无规则表时要求事件自带分钟字段，由 build 阶段过滤。
                    events = [dict(row) for row in conn.execute(
                        f"SELECT created_at, {room_col_plain}, {store_col_plain}, theater, exclude_reason, "
                        "NULL AS rule_id, NULL AS rule_name, NULL AS chat_time_out FROM timeout_event"
                    )]
    if isinstance(rows, dict):
        rows = rows.get("chat_store")
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError("chat_store 快照必须是对象列表或包含 chat_store 列表的对象")
    # 实时库模式下若统一分群快照可用，用最新门店/区域归属覆盖内存视图，防止陈旧周报。
    if chat_store_json is None and groups_client.is_available():
        resolved_by_room: dict[str, tuple[str, str]] = {}
        for row in rows:
            rid = str(row.get("room_id") or "").strip()
            raw_store = str(row.get("raw_store") or "").strip() or str(row.get("store") or "").strip()
            c_store, c_region = groups_client.resolve_group(rid, raw_store, row.get("theater"))
            new_store = c_store or ""
            new_region = c_region or ""
            row["store"] = new_store
            row["theater"] = new_region
            if rid:
                resolved_by_room[rid] = (new_store, new_region)
        if events:
            for ev in events:
                rid = str(ev.get("room_id") or "").strip()
                if rid and rid in resolved_by_room:
                    ev["store"], ev["theater"] = resolved_by_room[rid]
                else:
                    c_store, c_region = groups_client.resolve_group(rid, ev.get("store"), ev.get("theater"))
                    ev["store"] = c_store or ""
                    ev["theater"] = c_region or ""
    # JSONL 损坏则拒绝生成，不能悄悄少算失败/增量。
    metrics = []
    with Path(metrics_path).expanduser().open(encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise ValueError("metrics 每行必须为对象")
                if row.get("tier") == "groups" and parse_time(row.get("start")) is None:
                    raise ValueError("groups metrics 缺少有效 start")
                metrics.append(row)
    return rows, metrics, events, _load_json(timeout_summary_json) if timeout_summary_json else None


_WEEKDAY_CN = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}
_TRIGGER_TIME_RE = re.compile(r"周([一二三四五六日天])\s*([01]?\d|2[0-3]):([0-5]\d)")


def _notify_rules_file() -> Path:
    return Path(os.environ.get("CLEANER_NOTIFY_RULES_FILE") or (ROOT / "data" / "heroclaw_notify_rules.json"))


def _parse_weekly_trigger_time(raw) -> tuple[int, int, int] | None:
    m = _TRIGGER_TIME_RE.search(str(raw or ""))
    if not m:
        return None
    return (_WEEKDAY_CN[m.group(1)], int(m.group(2)), int(m.group(3)))


def _norm_store_key(name) -> str:
    text = str(name or "").strip()
    if not text:
        return ""
    text = re.sub(r"[（(]\s*[Tt]\s*[）)]$", "", text).strip()
    text = re.sub(r"[（(][^）)]*预约[^）)]*[）)]$", "", text).strip()
    return re.sub(r"\s+", "", text)


def _load_contacts_recipients(contacts_path=None, *, national_path=None) -> dict[str, list[dict]]:
    """读取猛士联络人共享目录与本系统全国收件人配置，按门店与全局角色汇总接收人。"""
    from national_recipients import NationalRecipientStore

    by_store: dict[str, list[dict]] = {}
    store_codes: dict[str, str] = {}
    all_recipients: list[dict] = []
    seen_all: set[tuple[str, str]] = set()
    national_recipients: list[dict] = []

    try:
        nr_store = NationalRecipientStore(national_path, contacts_path=contacts_path)
        for nr in nr_store.list_delivery():
            rec = {
                "name": nr["name"],
                "role": "national",
                "phone": nr.get("phone") or "",
                "open_id": nr.get("open_id") or "",
                "store": "",
                "region": "全国",
            }
            national_recipients.append(rec)
            k = ("national", rec["open_id"] or rec["phone"])
            if k not in seen_all:
                seen_all.add(k)
                all_recipients.append(rec)
    except Exception:
        logger.warning("读取全国收件人配置失败，跳过全国收件人解析")

    path = None
    if contacts_path:
        p = Path(contacts_path).expanduser()
        if p.is_file():
            path = p
    else:
        env_p = os.environ.get("MHERO_CONTACTS_EXPORT_PATH", "").strip()
        if env_p:
            p = Path(env_p).expanduser()
            if p.is_file():
                path = p
        elif os.environ.get("MHERO_CONTACTS_DISABLE", "").strip().lower() not in ("1", "true", "yes"):
            default_p = Path("/home/ubuntu/m-hero-run/data/contacts/store_directory.json")
            if default_p.is_file():
                path = default_p
    if path is None:
        return {"by_store": by_store, "store_codes": store_codes, "all": all_recipients, "national": national_recipients}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        logger.warning("读取联络人导出文件失败，跳过目录接收人解析")
        return {"by_store": by_store, "store_codes": store_codes, "all": all_recipients, "national": national_recipients}

    for s in payload.get("stores") or []:
        if not isinstance(s, dict):
            continue
        if str(s.get("status") or "active").lower() == "retired":
            continue
        sname = str(s.get("name") or "").strip()
        scode = str(s.get("code") or "").strip().upper()
        skey = _norm_store_key(sname)
        if skey and scode:
            store_codes[skey] = scode
        region = _canon_theater(s.get("region"))
        store_recs: list[dict] = []

        def _add(role: str, person: dict | None):
            if not isinstance(person, dict):
                return
            phone = str(person.get("phone") or "").strip()
            oid = str(person.get("open_id") or "").strip()
            if not phone and not oid:
                return
            rec = {
                "name": str(person.get("name") or "").strip(),
                "role": role,
                "phone": phone,
                "open_id": oid,
                "store": sname,
                "region": region,
            }
            store_recs.append(rec)
            k = (role, oid or phone)
            if k not in seen_all:
                seen_all.add(k)
                all_recipients.append(rec)

        managers = s.get("service_managers")
        if isinstance(managers, list) and managers:
            for mgr in managers:
                _add("store", mgr)
        else:
            _add("store", s.get("service_manager"))
        _add("supervisor", s.get("supervisor"))
        if skey and store_recs:
            by_store[skey] = store_recs
    return {"by_store": by_store, "store_codes": store_codes, "all": all_recipients, "national": national_recipients}


def _build_weekly_context(report: dict) -> dict[str, str]:
    cov = report.get("coverage") or {}
    valid_to = int(((report.get("timeout") or {}).get("valid")) or 0)
    return {
        "周期起止": f"{report['week_start']} ~ {report['week_end']}",
        "客户群总数": str(cov.get("groups", 0)),
        "覆盖率": f"{float(cov.get('coverage_rate', 0.0)) * 100:.1f}%",
        "本周新增群数": str(len(report.get("new_groups") or [])),
        "未配机器人群数": str(report.get("new_no_robot_groups", 0)),
        "有效超时次数": str(valid_to),
    }


def dispatch_alert_rules(report, *, notify_store, download_url="", contacts_path=None, national_path=None, dry_run=False):
    """按「通知管理」配置分发门店级异常督办规则（新增未配机器人群、门店有效超时达阈值）。"""
    summary = {"no_robot_dispatched": 0, "timeout_dispatched": 0}
    if notify_store is None:
        return summary
    try:
        from mhero_auth.heroclaw import dispatch_rule_to_recipients, is_heroclaw_enabled
    except Exception:
        return summary
    if not is_heroclaw_enabled():
        return summary

    no_robot_rules = [
        r for r in notify_store.active_rules_for_trigger("new_group_no_robot") if not _is_group_assign_rule(r)
    ]
    timeout_rules = [
        r for r in notify_store.active_rules_for_trigger("store_timeout_threshold") if not _is_group_assign_rule(r)
    ]
    if not no_robot_rules and not timeout_rules:
        return summary

    contacts = _load_contacts_recipients(contacts_path, national_path=national_path)
    base_ctx = _build_weekly_context(report)
    week = report.get("week_start") or ""
    week_end = report.get("week_end") or ""

    if no_robot_rules:
        by_store: dict[str, dict] = {}
        for row in report.get("new_groups") or []:
            sname = str(row.get("store") or "").strip()
            if not sname:
                continue
            item = by_store.setdefault(
                sname,
                {"store": sname, "theater": _canon_theater(row.get("theater")), "new_total": 0, "no_robot": 0, "sample_group": ""},
            )
            item["new_total"] += 1
            if not _robot(row):
                item["no_robot"] += 1
                if not item["sample_group"]:
                    item["sample_group"] = mask_sensitive_text(str(row.get("group_name") or "").strip()) or "未命名客户群"
        for rule in no_robot_rules:
            threshold = max(1, int((rule.get("trigger_params") or {}).get("threshold") or 1))
            rule_roles = set(rule.get("recipient_roles") or [])
            for sname in sorted(by_store):
                st = by_store[sname]
                if st["no_robot"] < threshold:
                    continue
                recs = list(contacts["by_store"].get(_norm_store_key(sname), []))
                if not rule_roles or "national" in rule_roles:
                    recs.extend(contacts.get("national") or [])
                has_direct = bool(recs) or bool(rule.get("custom_recipients")) or (
                    "group" in rule_roles and bool(str(rule.get("group_target") or "").strip())
                )
                if not has_direct:
                    continue
                skey = _norm_store_key(sname)
                scode = str((contacts.get("store_codes") or {}).get(skey) or "").strip().upper()
                store_url = build_store_detail_url(scode, store_name=sname)
                store_buttons = build_store_alert_buttons(scode, store_name=sname)
                ctx = {
                    **base_ctx,
                    "门店编码": scode,
                    "门店名称": sname,
                    "区域": st["theater"],
                    "本周新增群数": str(st["new_total"]),
                    "未配机器人群数": str(st["no_robot"]),
                    "群名称": st["sample_group"],
                }
                try:
                    res = dispatch_rule_to_recipients(
                        notify_store,
                        rule,
                        recipients=recs,
                        context=ctx,
                        client=_make_buttons_client(store_buttons),
                        origin_url=store_url,
                        action_url=store_url,
                        action_label="查看本店详情",
                        event_type="new_group_no_robot",
                        biz_key=f"cleaner-no-robot-{week}-{sname}",
                        dry_run=dry_run,
                    )
                    if (res.get("notify_sent") or 0) + (res.get("todo_sent") or 0) > 0:
                        summary["no_robot_dispatched"] += 1
                except Exception:
                    logger.warning("发送新增群未配机器人督办失败：%s", sname)

    if timeout_rules:
        store_rows = (report.get("timeout") or {}).get("by_store") or []
        for rule in timeout_rules:
            threshold = max(1, int((rule.get("trigger_params") or {}).get("threshold") or 3))
            rule_roles = set(rule.get("recipient_roles") or [])
            for st in store_rows:
                sname = str(st.get("store") or "").strip()
                valid = int(st.get("valid") or 0)
                if not sname or valid < threshold:
                    continue
                skey = _norm_store_key(sname)
                recs = list(contacts["by_store"].get(skey, []))
                if not rule_roles or "national" in rule_roles:
                    recs.extend(contacts.get("national") or [])
                has_direct = bool(recs) or bool(rule.get("custom_recipients")) or (
                    "group" in rule_roles and bool(str(rule.get("group_target") or "").strip())
                )
                if not has_direct:
                    continue
                theater_name = _canon_theater(st.get("theater"))
                scode = str((contacts.get("store_codes") or {}).get(skey) or "").strip().upper()
                store_url = build_store_detail_url(scode, store_name=sname)
                store_buttons = build_store_alert_buttons(scode, store_name=sname)
                ctx = {
                    **base_ctx,
                    "门店编码": scode,
                    "门店名称": sname,
                    "区域": theater_name,
                    "有效超时次数": str(valid),
                }
                try:
                    res = dispatch_rule_to_recipients(
                        notify_store,
                        rule,
                        recipients=recs,
                        context=ctx,
                        client=_make_buttons_client(store_buttons),
                        origin_url=store_url,
                        action_url=store_url,
                        action_label="查看本店详情",
                        event_type="store_timeout_threshold",
                        biz_key=f"cleaner-timeout-{week}-{sname}",
                        dry_run=dry_run,
                    )
                    if (res.get("notify_sent") or 0) + (res.get("todo_sent") or 0) > 0:
                        summary["timeout_dispatched"] += 1
                except Exception:
                    logger.warning("发送门店超时阈值督办失败：%s", sname)

    return summary


def run_weekly_report(week_start=None, *, dry_run=None, force=False, state_path=None,
                      chat_store_json=None, metrics_jsonl=None, timeout_summary_json=None,
                      db_path=None, out_dir=None, config_path=None, contacts_path=None, national_path=None):
    cfg = load_config(config_path)
    dry_run = cfg["dry_run"] if dry_run is None else dry_run
    if type(dry_run) is not bool or type(force) is not bool:
        raise ValueError("dry_run / force 必须为布尔值")
    week = week_bounds(week_start or previous_week_start())[0].date().isoformat()
    state_file = Path(state_path or cfg["state_path"]).expanduser()
    if not state_file.is_absolute():
        state_file = ROOT / state_file
    state_file = state_file.resolve()
    result = {"week_start": week, "dry_run": dry_run, "skipped": False, "state_path": str(state_file)}

    def skipped(reason):
        return {**result, "skipped": True, "skip_reason": reason}

    with report_lock(state_file) as acquired:
        if not acquired:
            return skipped("locked")
        state = load_state(state_file)
        previous = state.get(week)
        protected = previous is not None and previous["status"] in ("sent", "sending")
        if not dry_run and not force and previous:
            if previous["status"] == "sent":
                return skipped("sent")
            if previous["status"] == "sending":
                at = parse_time(previous.get("at"))
                if at is None or (datetime.now(SHANGHAI) - at).total_seconds() < cfg["sending_timeout_seconds"]:
                    return skipped("sending")

        def record(status, **extra):
            state[week] = {"status": status, "at": datetime.now(SHANGHAI).isoformat(), "chat_id": cfg["chat_id"], **extra}
            save_state(state_file, state)

        try:
            metrics_path = metrics_jsonl or cfg["metrics_path"]
            rows, metrics, events, summary = _load_inputs(db_path, chat_store_json, metrics_path, timeout_summary_json)
            report = build_weekly_report(week, rows, metrics, events, summary)
            report["sources"] = {"chat_store": str(chat_store_json or db_path or os.environ.get("CLEANER_DB_PATH") or ROOT / "timeout.db"),
                                 "metrics": str(metrics_path), "timeout_summary": str(timeout_summary_json or ""),
                                 "generated_at": datetime.now(SHANGHAI).isoformat()}
            directory = Path(out_dir) if out_dir is not None else REPORT_DIR
            filename = f"{week}_weekly.xlsx"
            excel = write_weekly_excel(report, directory / filename)
            weekly_page_url = build_weekly_reports_url()
            download_url = _resolve_weekly_download_url(cfg["link_base"], filename)
            brief = render_brief(report, download_url)
            brief_path = directory / "brief.txt"
            atomic_write(brief_path, lambda tmp: tmp.write_text(brief + "\n", encoding="utf-8"))
            atomic_write(directory / f"{week}_brief.txt", lambda tmp: tmp.write_text(brief + "\n", encoding="utf-8"))
            card = build_weekly_card(
                brief,
                download_url,
                title=f"拉群覆盖周报｜{report['week_start']} ~ {report['week_end']}",
                page_url=weekly_page_url,
            )
            result.update(report=report, brief=brief, download_url=download_url, page_url=weekly_page_url, card=card,
                          excel_path=str(excel), brief_path=str(brief_path))
        except Exception:
            if not protected:
                record("failed")
            raise
        if dry_run:
            if not protected:
                record("dry_run")
            return result
        notify_store = None
        notify_rule = None
        rule_configured = False
        rules_file = _notify_rules_file()
        try:
            from mhero_auth.heroclaw import NotifyConfigStore, is_heroclaw_enabled

            if rules_file.is_file() or is_heroclaw_enabled():
                notify_store = NotifyConfigStore("cleaner", rules_file)
                rule_configured = notify_store.has_trigger_configured("weekly_coverage_report")
                notify_rule = notify_store.primary_rule_for_trigger("weekly_coverage_report")
        except Exception:
            notify_store = None
            notify_rule = None
        if rule_configured and notify_rule is None and not force:
            return skipped("rule_disabled")

        target_chat_id = (
            (str(notify_rule.get("group_target") or "").strip() if notify_rule else "")
            or cfg["chat_id"]
        )
        delivery_mode = (notify_rule.get("delivery_mode") if notify_rule else None) or "notify"
        msg_format = (notify_rule.get("msg_format") if notify_rule else None) or "card"
        recipient_roles = list(notify_rule.get("recipient_roles") or []) if notify_rule else ["group"]
        weekly_ctx = _build_weekly_context(report)
        send_to_group = delivery_mode in ("notify", "both") and (
            not notify_rule or not recipient_roles or "group" in recipient_roles
        )

        record("sending")  # 必须先持久化；最终 sent 写失败时保留 sending。
        try:
            message = {}
            if send_to_group:
                push_title = f"拉群覆盖周报｜{report['week_start']} ~ {report['week_end']}"
                push_body = brief
                if notify_rule is not None:
                    try:
                        from mhero_auth.heroclaw import render_template_text

                        rendered_title = render_template_text(
                            notify_rule.get("title_template", ""), weekly_ctx, system_id="cleaner"
                        ).strip()
                        if rendered_title:
                            push_title = rendered_title
                        rendered_body = render_template_text(
                            notify_rule.get("body_template", ""), weekly_ctx, system_id="cleaner"
                        ).strip()
                        if rendered_body:
                            push_body = rendered_body if brief in rendered_body else f"{rendered_body}\n\n{brief}"
                    except Exception:
                        pass
                push_card = (
                    build_weekly_card(push_body, download_url, title=push_title, page_url=weekly_page_url)
                    if notify_rule is not None
                    else card
                )
                try:
                    from mhero_auth.heroclaw import heroclaw_context
                except Exception:
                    heroclaw_context = None

                weekly_group_buttons = build_weekly_summary_buttons(download_url=download_url)

                def _send_group():
                    if msg_format == "text":
                        return _invoke_chat_sender(
                            send_chat_text,
                            target_chat_id,
                            f"{push_title}\n{push_body}",
                            action_url=weekly_page_url,
                            action_label=WEEKLY_REPORT_ACTION_LABEL,
                            event_type="weekly_coverage_report",
                            buttons=weekly_group_buttons,
                        )
                    return _invoke_chat_sender(
                        send_chat_card,
                        target_chat_id,
                        push_card,
                        action_url=weekly_page_url,
                        action_label=WEEKLY_REPORT_ACTION_LABEL,
                        event_type="weekly_coverage_report",
                        buttons=weekly_group_buttons,
                    )

                if heroclaw_context is not None:
                    with heroclaw_context(
                        rule_id=(notify_rule or {}).get("id", "cleaner_weekly_report"),
                        scene=(notify_rule or {}).get("name", "客户群覆盖与超时统计周报推送"),
                        event_type="weekly_coverage_report",
                        action_url=weekly_page_url,
                        action_label=WEEKLY_REPORT_ACTION_LABEL,
                        biz_key=f"cleaner-weekly-{week}",
                    ):
                        message = _send_group()
                else:
                    message = _send_group()

            if notify_store is not None and notify_rule and not _is_group_assign_rule(notify_rule):
                try:
                    from mhero_auth.heroclaw import dispatch_rule_to_recipients, is_heroclaw_enabled

                    if is_heroclaw_enabled():
                        dir_recipients = []
                        if set(recipient_roles) & {"supervisor", "store", "national"}:
                            dir_recipients = _load_contacts_recipients(
                                contacts_path, national_path=national_path
                            )["all"]
                        has_people = bool(notify_rule.get("custom_recipients")) or bool(dir_recipients)
                        if has_people:
                            rule_without_group = {**notify_rule, "group_target": ""}
                            weekly_person_buttons = build_weekly_summary_buttons()
                            dispatch_rule_to_recipients(
                                notify_store,
                                rule_without_group,
                                recipients=dir_recipients,
                                context=weekly_ctx,
                                client=_make_buttons_client(weekly_person_buttons),
                                origin_url=weekly_page_url,
                                action_url=weekly_page_url,
                                action_label=WEEKLY_REPORT_ACTION_LABEL,
                                event_type="weekly_coverage_report",
                                biz_key=f"cleaner-weekly-{week}",
                            )
                except Exception:
                    logger.warning("按通知管理规则分发周报个人接收人失败")

            if notify_store is not None:
                result["alerts"] = dispatch_alert_rules(
                    report,
                    notify_store=notify_store,
                    download_url=download_url,
                    contacts_path=contacts_path,
                    national_path=national_path,
                    dry_run=False,
                )
        except Exception:
            if protected:
                state[week] = previous
                save_state(state_file, state)
            else:
                record("failed")
            raise
        record("sent", message_id=(message or {}).get("message_id"))
        return result


def _should_run_scheduled(cfg: dict, now: datetime) -> bool:
    rules_file = _notify_rules_file()
    if rules_file.is_file():
        try:
            from mhero_auth.heroclaw import NotifyConfigStore

            store = NotifyConfigStore("cleaner", rules_file)
            if store.has_trigger_configured("weekly_coverage_report"):
                rule = store.primary_rule_for_trigger("weekly_coverage_report")
                if rule is None:
                    return False
                parsed = _parse_weekly_trigger_time((rule.get("trigger_params") or {}).get("trigger_time"))
                target = parsed or (cfg["weekday"], cfg["hour"], cfg["minute"])
                return (now.weekday(), now.hour, now.minute) == target
        except Exception:
            pass
    return bool(cfg["enabled"]) and (now.weekday(), now.hour, now.minute) == (cfg["weekday"], cfg["hour"], cfg["minute"])


def main(argv=None):
    parser = argparse.ArgumentParser(description="拉群覆盖上一完整自然周周报，默认 dry-run")
    parser.add_argument("--week")
    modes = parser.add_mutually_exclusive_group()
    # 手动默认 dry-run，避免配置 dry_run=false 时误发；--send 显式发送；--scheduled 跟随配置。
    modes.add_argument("--dry-run", dest="dry_run", action="store_const", const=True, default=True)
    modes.add_argument("--send", dest="dry_run", action="store_const", const=False)
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--scheduled", action="store_true", help="仅 enabled=true 且到配置的星期/时间才运行，供每日 cron")
    for flag in ("config", "state-path", "chat-store-json", "metrics-jsonl", "timeout-summary-json", "db-path", "out"):
        parser.add_argument("--" + flag, type=Path)
    args = parser.parse_args(argv)
    try:
        cfg = load_config(args.config)
        now = datetime.now(SHANGHAI)
        if args.scheduled and not _should_run_scheduled(cfg, now):
            print("周报调度未启用或未到计划时间，跳过")
            return 0
        dry_run = None if args.scheduled else args.dry_run
        result = run_weekly_report(args.week, dry_run=dry_run, force=args.force, config_path=args.config,
                                   state_path=args.state_path, chat_store_json=args.chat_store_json,
                                   metrics_jsonl=args.metrics_jsonl, timeout_summary_json=args.timeout_summary_json,
                                   db_path=args.db_path, out_dir=args.out)
    except (ValueError, OSError, RuntimeError, sqlite3.Error) as exc:
        parser.exit(1, f"周报失败：{exc}\n")
    if result["skipped"]:
        print(f"周报跳过：{result['skip_reason']}")
    else:
        print("模式：" + ("dry-run" if result["dry_run"] else "已发送"))
        print(result["brief"])
        print(f"Excel：{result['excel_path']}\n简报：{result['brief_path']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
