"""统一门店与用户分群（m-hero-groups）客户端（标准库零依赖）。

供企业微信管理在 SCRM 同步、历史数据清洗、页面按分群筛选与客户群归属管理时引用单一权威门店主目录：
- 优先读取本地原子导出 JSON（`MHERO_GROUPS_EXPORT_PATH`），按 (mtime_ns, size) 自动热更新；
- 次选 HTTP `/api/v1/export`（`MHERO_GROUPS_URL` + 可选 `MHERO_GROUPS_TOKEN`）；
- 客户群归属读写通过 `MHERO_GROUPS_URL`（默认 `http://127.0.0.1:9016`）直连权威 API；
- 未配置时（如离线单元测试）返回未就绪状态，不阻断原流程。
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Iterable

from privacy_mask import mask_optional_text, mask_phone, mask_sensitive_text

DEFAULT_PUBLIC_BASE_URL = "https://sso-after-sales.m-hero.com"
DEFAULT_GROUPS_DB_PATH = "/home/ubuntu/m-hero-run/data/store-groups/store_groups.sqlite3"
_LOCAL_DEV_HOSTS = frozenset({"127.0.0.1", "localhost", "testserver", "::1"})
_URL_DISABLED_VALUES = frozenset({"0", "off", "false", "no", "none", "disabled"})
_SQLITE_CHUNK_SIZE = 400

STORE_SYSTEM_ROUTES: tuple[tuple[str, str, str, str, int], ...] = (
    ("groups", "门店总档案", "总档案", "/segments/stores/{code}", 9016),
    ("contacts", "猛士联络人", "联络人", "/contacts/stores/{code}", 9015),
    ("cleaner", "企业微信管理", "企业微信", "/timeout/stores/{code}", 5001),
    ("report", "区域报表", "区域报表", "/report/stores/{code}", 9013),
    ("nss", "NSS 问卷提醒", "NSS 回访", "/nss/stores/{code}", 9005),
    ("accident", "事故车提醒", "事故车", "/accident/stores/{code}", 9000),
    ("vip", "VIP 保养提醒", "VIP 保养", "/vip/stores/{code}", 9002),
)
_STORE_SYSTEM_ENV = {
    "groups": "MHERO_GROUPS_URL",
    "contacts": "MHERO_CONTACTS_URL",
    "cleaner": "MHERO_CLEANER_URL",
    "report": "MHERO_REPORT_URL",
    "nss": "MHERO_NSS_URL",
    "accident": "MHERO_ACCIDENT_URL",
    "vip": "MHERO_VIP_URL",
}

STANDARD_REGIONS = ("华北区", "华东区", "华南区", "华中区", "西南区", "西北区")

_REGION_ALIASES = {
    "华中1区": "华中区",
    "华中2区": "华中区",
    "华中一区": "华中区",
    "华中二区": "华中区",
    "华中": "华中区",
    "华北": "华北区",
    "华东": "华东区",
    "华南": "华南区",
    "西南": "西南区",
    "西北": "西北区",
    "武汉特区": "华中区",
    "华中战区": "华中区",
    "华北战区": "华北区",
    "华东战区": "华东区",
    "华南战区": "华南区",
    "西南战区": "西南区",
    "西北战区": "西北区",
    "东北战区": "华北区",
}

_CACHE: dict[str, Any] = {
    "path": None,
    "sig": None,
    "fetched_at": 0.0,
    "payload": {},
    "idx": {},
}


class GroupsApiError(RuntimeError):
    """调用 m-hero-groups 权威客户群归属接口失败。"""

    def __init__(self, message: str, *, status_code: int = 502) -> None:
        super().__init__(message)
        self.status_code = status_code


def normalize_store_name(name: str | None) -> str:
    text = str(name or "").strip()
    if not text:
        return ""
    text = re.sub(r"[（(]\s*[Tt]\s*[）)]$", "", text).strip()
    text = re.sub(r"[（(][^）)]*预约[^）)]*[）)]$", "", text).strip()
    return re.sub(r"\s+", "", text)


def normalize_region(raw: str | None) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    return _REGION_ALIASES.get(text, text)


def _resolve_export_path() -> Path | None:
    raw = os.environ.get("MHERO_GROUPS_EXPORT_PATH", "").strip()
    if raw:
        p = Path(raw).expanduser()
        return p if p.is_file() else None
    # 生产默认路径（仅当存在时自动加载；未显式禁用）
    if os.environ.get("MHERO_GROUPS_DISABLE", "").strip() in ("1", "true", "yes"):
        return None
    default = Path("/home/ubuntu/m-hero-run/data/store-groups/store_groups.json")
    return default if default.is_file() else None


def _rebuild_index(payload: dict[str, Any]) -> dict[str, Any]:
    stores = payload.get("stores") or []
    by_code: dict[str, dict[str, Any]] = {}
    by_code_upper: dict[str, dict[str, Any]] = {}
    by_name: dict[str, dict[str, Any]] = {}
    by_norm: dict[str, dict[str, Any]] = {}
    by_alias: dict[str, dict[str, Any]] = {}
    by_alias_norm: dict[str, dict[str, Any]] = {}
    for s in stores:
        code = str(s.get("code") or "").strip()
        name = str(s.get("name") or "").strip()
        if not code:
            continue
        by_code[code] = s
        by_code_upper[code.upper()] = s
        legacy_code = str(s.get("legacy_code") or "").strip()
        if legacy_code:
            by_code_upper.setdefault(legacy_code.upper(), s)
        if name:
            by_name[name] = s
            by_norm[normalize_store_name(name)] = s
        extra_aliases = list(s.get("aliases") or [])
        legacy_name = str(s.get("legacy_name") or "").strip()
        if legacy_name:
            extra_aliases.append(legacy_name)
        for raw_alias in extra_aliases:
            al = str(raw_alias or "").strip()
            if not al:
                continue
            by_alias.setdefault(al, s)
            al_norm = normalize_store_name(al)
            if al_norm:
                by_alias_norm.setdefault(al_norm, s)

    raw_mappings = payload.get("store_mappings") or {}
    norm_mappings: dict[str, dict[str, Any]] = {}
    code_mappings: dict[str, dict[str, Any]] = {}
    for raw_name, rec in raw_mappings.items():
        if not isinstance(rec, dict):
            continue
        nk = normalize_store_name(raw_name)
        if nk and nk not in norm_mappings:
            norm_mappings[nk] = rec
        rc = str(rec.get("raw_code") or "").strip()
        if rc and rc not in code_mappings:
            code_mappings[rc] = rec

    segments = payload.get("segments") or []
    seg_by_slug: dict[str, dict[str, Any]] = {}
    for seg in segments:
        if not isinstance(seg, dict):
            continue
        slug = str(seg.get("slug") or seg.get("id") or "").strip()
        if slug:
            seg_by_slug[slug] = seg
    return {
        "by_code": by_code,
        "by_code_upper": by_code_upper,
        "by_name": by_name,
        "by_norm": by_norm,
        "by_alias": by_alias,
        "by_alias_norm": by_alias_norm,
        "raw_mappings": raw_mappings,
        "norm_mappings": norm_mappings,
        "code_mappings": code_mappings,
        "group_assignments": payload.get("group_assignments") or {},
        "seg_by_slug": seg_by_slug,
    }


def reset_cache() -> None:
    _CACHE.update({"path": None, "sig": None, "fetched_at": 0.0, "payload": {}, "idx": {}})


def load_snapshot(*, force: bool = False) -> dict[str, Any]:
    path = _resolve_export_path()
    if path is not None:
        try:
            st = path.stat()
            sig = (st.st_mtime_ns, st.st_size)
            if not force and _CACHE["payload"] and _CACHE["path"] == path and _CACHE["sig"] == sig:
                return _CACHE["payload"]
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("stores"):
                _CACHE["path"] = path
                _CACHE["sig"] = sig
                _CACHE["payload"] = data
                _CACHE["idx"] = _rebuild_index(data)
                return data
        except (OSError, ValueError):
            pass

    url = os.environ.get("MHERO_GROUPS_URL", "").strip().rstrip("/")
    if url:
        now = time.monotonic()
        if not force and _CACHE["payload"] and (now - _CACHE["fetched_at"]) < 60.0:
            return _CACHE["payload"]
        endpoint = url if "/api/v1/export" in url else f"{url}/api/v1/export"
        headers = {"Accept": "application/json"}
        tok = os.environ.get("MHERO_GROUPS_TOKEN", "").strip()
        if tok:
            headers["Authorization"] = f"Bearer {tok}"
        try:
            req = urllib.request.Request(endpoint, headers=headers, method="GET")
            with urllib.request.urlopen(req, timeout=4.0) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            if isinstance(data, dict) and data.get("stores"):
                _CACHE["fetched_at"] = now
                _CACHE["payload"] = data
                _CACHE["idx"] = _rebuild_index(data)
                return data
        except (urllib.error.URLError, TimeoutError, ValueError, OSError):
            pass

    return {}


def is_available() -> bool:
    return bool(load_snapshot().get("stores"))


def resolve_store(raw_name_or_code: str | None) -> dict[str, Any] | None:
    key = str(raw_name_or_code or "").strip()
    if not key or not is_available():
        return None
    idx = _CACHE["idx"]
    by_code = idx["by_code"]
    by_code_upper = idx.get("by_code_upper") or {}
    if key in by_code:
        st = by_code[key]
        return {"code": st["code"], "name": st["name"], "region": st["region"], "status": "mapped"}
    if key.upper() in by_code_upper:
        st = by_code_upper[key.upper()]
        return {"code": st["code"], "name": st["name"], "region": st["region"], "status": "mapped"}
    if key in idx["by_name"]:
        st = idx["by_name"][key]
        return {"code": st["code"], "name": st["name"], "region": st["region"], "status": "mapped"}
    nk = normalize_store_name(key)
    if nk in idx["by_norm"]:
        st = idx["by_norm"][nk]
        return {"code": st["code"], "name": st["name"], "region": st["region"], "status": "mapped"}
    al_st = idx["by_alias"].get(key) or (idx["by_alias_norm"].get(nk) if nk else None)
    if al_st is not None:
        return {"code": al_st["code"], "name": al_st["name"], "region": al_st["region"], "status": "mapped"}
    mp = idx["raw_mappings"].get(key) or idx["norm_mappings"].get(nk) or idx["code_mappings"].get(key)
    if mp:
        status = mp.get("status") or "pending"
        tc = mp.get("target_code") or ""
        if status == "mapped" and tc in by_code:
            st = by_code[tc]
            return {"code": st["code"], "name": st["name"], "region": st["region"], "status": "mapped"}
        return {"code": "", "name": "", "region": "", "status": status}
    return None


def lookup_group_assignment_local(room_id: str | None) -> dict[str, Any] | None:
    """仅从本地快照或 store_groups.sqlite3 查询单个客户群当前归属状态与区域，不触发额外 HTTP。"""
    rid = str(room_id or "").strip()
    if not rid or _is_groups_disabled():
        return None
    if _resolve_export_path() is not None or _CACHE["payload"]:
        if is_available():
            idx = _CACHE["idx"]
            ga = (idx.get("group_assignments") or {}).get(rid)
            if isinstance(ga, dict):
                tc = str(ga.get("target_code") or "").strip().upper()
                st = (idx.get("by_code_upper") or {}).get(tc) or (idx.get("by_code") or {}).get(tc) if tc else None
                return {
                    "room_id": rid,
                    "status": str(ga.get("status") or "").strip(),
                    "target_code": tc,
                    "target_name": str((st or {}).get("name") or "").strip(),
                    "target_region": normalize_region((st or {}).get("region") or ga.get("target_region") or ""),
                }
    db_path = _resolve_groups_db_path()
    if db_path is not None:
        conn: sqlite3.Connection | None = None
        try:
            uri = f"file:{urllib.parse.quote(str(db_path.resolve()))}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=1.5)
            conn.row_factory = sqlite3.Row
            tables = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "group_assignments" in tables:
                cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(group_assignments)").fetchall()}
                if "room_id" in cols and "status" in cols and "target_code" in cols:
                    row = conn.execute(
                        "SELECT g.room_id, g.status, g.target_code, s.name AS target_name, s.region AS target_region "
                        "FROM group_assignments g "
                        "LEFT JOIN canonical_stores s ON UPPER(s.code) = UPPER(g.target_code) "
                        "WHERE g.room_id = ? LIMIT 1",
                        (rid,),
                    ).fetchone()
                    if row is not None:
                        return {
                            "room_id": rid,
                            "status": str(row["status"] or "").strip(),
                            "target_code": str(row["target_code"] or "").strip().upper(),
                            "target_name": str(row["target_name"] or "").strip(),
                            "target_region": normalize_region(row["target_region"] or ""),
                        }
        except (sqlite3.Error, OSError):
            pass
        finally:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
    return None


def resolve_group(
    room_id: str | None,
    raw_store: str | None = None,
    raw_theater: str | None = None,
) -> tuple[str | None, str | None]:
    """将客户群的原始门店与战区清洗为「110 家标准门店 + 售后区域」。

    - 当 m-hero-groups 快照可用时：严格按统一分群系统返回标准店名与售后区域；
      待分配（pending）或非门店（non_store）返回 (None, None)，不污染标准门店报表。
    - 当 m-hero-groups 未配置时：原样保留（用于离线单测与本地隔离环境）。
    """
    if not is_available():
        return raw_store, raw_theater

    idx = _CACHE["idx"]
    rid = str(room_id or "").strip()
    if rid:
        ga = idx.get("group_assignments", {}).get(rid)
        if ga:
            tc = ga.get("target_code") or ""
            st = idx["by_code"].get(tc) if tc else None
            if ga.get("status") == "assigned" and st:
                return st["name"], st["region"]
            return None, None

    if raw_store:
        res = resolve_store(raw_store)
        if res is not None:
            if res["status"] == "mapped" and res["name"]:
                return res["name"], res["region"]
            return None, None

    return None, None


def list_segments() -> list[dict[str, Any]]:
    snap = load_snapshot()
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in snap.get("segments") or []:
        if not isinstance(raw, dict):
            continue
        etype = str(raw.get("entity_type") or "store").strip().lower()
        if etype and etype != "store":
            continue
        slug = str(raw.get("slug") or raw.get("id") or "").strip()
        if not slug or slug in seen:
            continue
        seen.add(slug)
        codes = [str(c).strip() for c in (raw.get("store_codes") or []) if str(c).strip()]
        item = dict(raw)
        item["slug"] = slug
        item["store_codes"] = codes
        item["store_count"] = int(raw["store_count"]) if raw.get("store_count") is not None else len(codes)
        out.append(item)
    return out


def segment_store_names(slug: str) -> set[str]:
    if not slug or not is_available():
        return set()
    idx = _CACHE["idx"]
    seg = idx.get("seg_by_slug", {}).get(str(slug).strip())
    if not seg:
        return set()
    by_code = idx["by_code"]
    by_code_upper = idx.get("by_code_upper") or {}
    names: set[str] = set()
    for raw_c in seg.get("store_codes") or []:
        c = str(raw_c or "").strip()
        st = by_code.get(c) or by_code_upper.get(c.upper())
        if st and st.get("name"):
            names.add(str(st["name"]).strip())
    return names


def _load_db_store_codes_by_name() -> dict[str, str]:
    db_path = _resolve_groups_db_path()
    if db_path is None:
        return {}
    conn: sqlite3.Connection | None = None
    try:
        uri = f"file:{urllib.parse.quote(str(db_path.resolve()))}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=1.5)
        conn.row_factory = sqlite3.Row
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(canonical_stores)").fetchall()}
        if "code" not in cols or "name" not in cols:
            return {}
        out: dict[str, str] = {}
        for row in conn.execute("SELECT code, name FROM canonical_stores"):
            c = str(row["code"] or "").strip().upper()
            n = str(row["name"] or "").strip()
            if c and n:
                out[n] = c
        return out
    except (sqlite3.Error, OSError):
        return {}
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass


def canonical_store_codes_by_name() -> dict[str, str]:
    if _is_groups_disabled():
        return {}
    if _resolve_export_path() is not None or _CACHE["payload"]:
        if is_available():
            return {
                str(st["name"]).strip(): str(st["code"]).strip().upper()
                for st in _CACHE["idx"]["by_code"].values()
                if st.get("name") and st.get("code")
            }
    return _load_db_store_codes_by_name()


def resolve_store_code(name_or_code: str | None) -> str:
    """将门店名称/别名/编码解析为标准门店编码（大写）；优先本地快照与只读库，不触发额外 HTTP。"""
    key = str(name_or_code or "").strip()
    if not key or _is_groups_disabled():
        return ""
    if _resolve_export_path() is not None or _CACHE["payload"]:
        res = resolve_store(key)
        if res and res.get("status") == "mapped" and res.get("code"):
            return str(res["code"]).strip().upper()
    db_map = _load_db_store_codes_by_name()
    if db_map:
        if key in db_map:
            return db_map[key]
        if key.upper() in set(db_map.values()):
            return key.upper()
        nk = normalize_store_name(key)
        for nm, code in db_map.items():
            if normalize_store_name(nm) == nk:
                return code
    return ""


def store_profile_url(store_code: str | None, *, system: str = "groups", host_header: str = "") -> str:
    """构造指定业务系统的单店档案页链接（优先复用 mhero_auth.store_groups，缺失时优雅降级）。"""
    try:
        from mhero_auth.store_groups import store_profile_url as _sg_store_url

        return _sg_store_url(store_code, system=system, host_header=host_header)
    except Exception:
        pass
    val = str(store_code or "").strip().upper()
    if not val:
        return ""
    sys_key = str(system or "groups").strip().lower()
    route = next((r for r in STORE_SYSTEM_ROUTES if r[0] == sys_key), STORE_SYSTEM_ROUTES[0])
    _, _, _, path_tpl, port = route
    quoted = urllib.parse.quote(val, safe="")
    host = _extract_host_name(host_header)
    if host in _LOCAL_DEV_HOSTS:
        env_var = _STORE_SYSTEM_ENV.get(route[0], "")
        override = os.environ.get(env_var, "").strip() if env_var else ""
        if override and override.lower() not in _URL_DISABLED_VALUES:
            base = override.rstrip("/")
            if base.endswith("/api/v1/export"):
                base = base[: -len("/api/v1/export")].rstrip("/")
            return f"{base}/stores/{quoted}"
        return f"http://127.0.0.1:{port}/stores/{quoted}"
    pub_base = (os.environ.get("MHERO_PUBLIC_BASE_URL") or "").strip().rstrip("/") or DEFAULT_PUBLIC_BASE_URL
    return f"{pub_base}{path_tpl.format(code=quoted)}"


def build_store_cross_links(
    store_code: str | None,
    *,
    current_system: str = "cleaner",
    host_header: str = "",
) -> list[dict[str, Any]]:
    """生成 7 系统单店切换栏链接列表（优先复用 mhero_auth.store_groups，缺失时优雅降级）。"""
    try:
        from mhero_auth.store_groups import build_store_cross_links as _sg_cross

        links = _sg_cross(store_code, current_system=current_system, host_header=host_header)
        if isinstance(links, list):
            return links
    except Exception:
        pass
    val = str(store_code or "").strip().upper()
    if not val:
        return []
    cur = str(current_system or "").strip().lower()
    return [
        {
            "id": sid,
            "label": label,
            "short_label": short_label,
            "url": store_profile_url(val, system=sid, host_header=host_header),
            "active": sid == cur,
        }
        for sid, label, short_label, _, _ in STORE_SYSTEM_ROUTES
    ]


def _normalize_store_detail_record(raw: dict[str, Any], code_upper: str, *, host_header: str = "") -> dict[str, Any]:
    mgrs_raw = raw.get("service_manager_names")
    mgr_names: list[str] = []
    if isinstance(mgrs_raw, list):
        for m in mgrs_raw:
            nm = str(m.get("name") if isinstance(m, dict) else m or "").strip()
            if nm and nm not in mgr_names:
                mgr_names.append(mask_sensitive_text(nm))
    elif isinstance(raw.get("service_managers"), list):
        for m in raw.get("service_managers") or []:
            nm = str(m.get("name") if isinstance(m, dict) else m or "").strip()
            if nm and nm not in mgr_names:
                mgr_names.append(mask_sensitive_text(nm))
    code_val = str(raw.get("code") or code_upper).strip().upper()
    return {
        "found": bool(raw.get("name") or raw.get("found")),
        "code": code_val,
        "name": mask_sensitive_text(str(raw.get("name") or "").strip()),
        "region": normalize_region(raw.get("region")),
        "store_type": str(raw.get("store_type") or "").strip(),
        "store_func": str(raw.get("store_func") or "").strip(),
        "full_name": mask_sensitive_text(str(raw.get("full_name") or "").strip()),
        "address": mask_sensitive_text(str(raw.get("address") or "").strip()),
        "email": str(raw.get("email") or "").strip(),
        "joined_at": str(raw.get("joined_at") or "").strip(),
        "supervisor_name": mask_sensitive_text(str(raw.get("supervisor_name") or "").strip()),
        "service_manager_names": mgr_names,
        "tech_support": mask_sensitive_text(str(raw.get("tech_support") or "").strip()),
        "tech_director": mask_sensitive_text(str(raw.get("tech_director") or "").strip()),
        "tech_region": str(raw.get("tech_region") or "").strip(),
        "status": str(raw.get("status") or "active").strip(),
        "legacy_code": str(raw.get("legacy_code") or "").strip(),
        "legacy_name": mask_sensitive_text(str(raw.get("legacy_name") or "").strip()),
        "cross_links": build_store_cross_links(code_val, current_system="cleaner", host_header=host_header),
    }


def lookup_store_detail(store_code: str | None, *, host_header: str = "") -> dict[str, Any]:
    """按门店编码查询标准门店扩展信息与 7 系统切换栏（优先 mhero_auth.store_groups + 本地快照 + 只读库）。"""
    code_upper = str(store_code or "").strip().upper()
    if not code_upper:
        return {"found": False, "code": "", "name": "", "region": "", "cross_links": []}
    if not _is_groups_disabled():
        # 1) 优先尝试共享底座 mhero_auth.store_groups.lookup_store_detail
        try:
            from mhero_auth.store_groups import lookup_store_detail as _sg_detail

            sg = _sg_detail(code_upper, host_header=host_header)
            if isinstance(sg, dict) and (sg.get("name") or sg.get("found")):
                return _normalize_store_detail_record(sg, code_upper, host_header=host_header)
        except Exception:
            pass
        # 2) 本地快照回退
        if is_available():
            idx = _CACHE["idx"]
            st = (idx.get("by_code_upper") or {}).get(code_upper) or (idx.get("by_code") or {}).get(code_upper)
            if isinstance(st, dict):
                return _normalize_store_detail_record(st, code_upper, host_header=host_header)
        # 3) 只读 store_groups.sqlite3 回退
        db_path = _resolve_groups_db_path()
        if db_path is not None:
            conn: sqlite3.Connection | None = None
            try:
                uri = f"file:{urllib.parse.quote(str(db_path.resolve()))}?mode=ro"
                conn = sqlite3.connect(uri, uri=True, timeout=1.5)
                conn.row_factory = sqlite3.Row
                cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(canonical_stores)").fetchall()}
                if "code" in cols and "name" in cols:
                    row = conn.execute(
                        "SELECT * FROM canonical_stores WHERE UPPER(code) = ? LIMIT 1",
                        (code_upper,),
                    ).fetchone()
                    if row is None and "legacy_code" in cols:
                        row = conn.execute(
                            "SELECT * FROM canonical_stores WHERE UPPER(legacy_code) = ? LIMIT 1",
                            (code_upper,),
                        ).fetchone()
                    if row is not None:
                        rec = dict(row)
                        if "service_managers_json" in rec and not rec.get("service_manager_names"):
                            try:
                                rec["service_managers"] = json.loads(rec.get("service_managers_json") or "[]")
                            except ValueError:
                                rec["service_managers"] = []
                        return _normalize_store_detail_record(rec, code_upper, host_header=host_header)
            except (sqlite3.Error, OSError):
                pass
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except sqlite3.Error:
                        pass
    return _normalize_store_detail_record({"code": code_upper}, code_upper, host_header=host_header)


def _groups_api_base() -> str:
    raw = os.environ.get("MHERO_GROUPS_URL", "").strip().rstrip("/")
    if raw:
        if raw.endswith("/api/v1/export"):
            raw = raw[: -len("/api/v1/export")]
        return raw.rstrip("/")
    if os.environ.get("MHERO_GROUPS_DISABLE", "").strip().lower() in ("1", "true", "yes"):
        return ""
    return "http://127.0.0.1:9016"


def _groups_api_headers(*, json_body: bool = False) -> dict[str, str]:
    headers = {"Accept": "application/json"}
    tok = os.environ.get("MHERO_GROUPS_TOKEN", "").strip()
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
        headers["X-MHero-Token"] = tok
    if json_body:
        headers["Content-Type"] = "application/json"
    return headers


def _request_groups_api(
    path: str,
    *,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    timeout: float = 8.0,
) -> dict[str, Any]:
    base = _groups_api_base()
    if not base:
        raise GroupsApiError("客户群归属服务暂未启用", status_code=503)
    url = f"{base}{path}"
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        headers=_groups_api_headers(json_body=payload is not None),
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            parsed = json.loads(raw) if raw else {}
            return parsed if isinstance(parsed, dict) else {}
    except urllib.error.HTTPError as exc:
        err_msg = "客户群归属操作失败，请稍后重试"
        try:
            body = exc.read().decode("utf-8", errors="ignore")
            parsed = json.loads(body) if body else {}
            if isinstance(parsed, dict) and parsed.get("error"):
                err_msg = str(parsed["error"])
        except Exception:
            pass
        raise GroupsApiError(err_msg, status_code=exc.code) from None
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        raise GroupsApiError("客户群归属数据暂不可用，请稍后重试", status_code=502) from None


def fetch_group_assignments(
    *,
    status: str = "",
    region: str = "",
    store_code: str = "",
    raw_store: str = "",
    robot: str = "all",
    q: str = "",
    page: int = 1,
    size: int = 50,
) -> dict[str, Any]:
    params: dict[str, Any] = {"page": max(1, int(page)), "size": max(1, min(200, int(size)))}
    if status:
        params["status"] = status
    if region:
        params["region"] = region
    if store_code:
        params["store_code"] = store_code
    if raw_store:
        params["raw_store"] = raw_store
    if robot in ("all", "1", "0"):
        params["robot"] = robot
    if q:
        params["q"] = q
    qs = urllib.parse.urlencode(params)
    data = _request_groups_api(f"/api/v1/groups?{qs}", method="GET")
    stores = data.get("stores")
    if not isinstance(stores, list) or not stores:
        snap = load_snapshot()
        stores = [s for s in (snap.get("stores") or []) if isinstance(s, dict)]
    regions = data.get("regions")
    if not isinstance(regions, list) or not regions:
        regions = list(STANDARD_REGIONS)
    summary = data.get("summary")
    if not isinstance(summary, dict):
        total = int(data.get("total") or 0)
        summary = {
            "groups_total": total,
            "groups_assigned": 0,
            "groups_pending": 0,
            "groups_non_store": 0,
        }
    rows = list(data.get("rows") or [])
    for row in rows:
        if not isinstance(row, dict):
            continue
        for k in ("group_name", "owner_name", "owner_dept", "raw_store", "note"):
            if k in row and isinstance(row[k], str):
                row[k] = mask_sensitive_text(row[k])
    return {
        "total": int(data.get("total") or 0),
        "page": int(data.get("page") or page),
        "size": int(data.get("size") or size),
        "rows": rows,
        "summary": summary,
        "stores": stores,
        "regions": regions,
    }


def assign_group_remote(
    room_id: str,
    *,
    target_code: str | None,
    status: str,
    note: str = "",
    actor: str = "",
    actor_role: str = "",
) -> dict[str, Any]:
    rid = str(room_id or "").strip()
    if not rid:
        raise GroupsApiError("缺少客户群标识", status_code=400)
    return _request_groups_api(
        f"/api/v1/groups/{urllib.parse.quote(rid, safe='')}/assign",
        method="POST",
        payload={
            "target_code": target_code or "",
            "status": status,
            "note": note,
            "actor": actor,
            "actor_role": actor_role,
        },
    )


def batch_assign_groups_remote(
    room_ids: list[str],
    *,
    target_code: str | None,
    status: str,
    note: str = "",
    actor: str = "",
    actor_role: str = "",
) -> dict[str, Any]:
    cleaned = [str(r or "").strip() for r in room_ids if str(r or "").strip()]
    if not cleaned:
        raise GroupsApiError("请先选择至少一个客户群", status_code=400)
    return _request_groups_api(
        "/api/v1/groups/batch-assign",
        method="POST",
        payload={
            "room_ids": cleaned,
            "target_code": target_code or "",
            "status": status,
            "note": note,
            "actor": actor,
            "actor_role": actor_role,
        },
    )


def import_order_group_links_remote(
    filename: str,
    content: bytes,
    *,
    actor: str = "",
    actor_role: str = "",
    timeout: float = 60.0,
) -> dict[str, Any]:
    """将上传的订单-车架号-客户群关联表透传至 m-hero-groups 持久化并重算关联。"""
    base = _groups_api_base()
    if not base:
        raise GroupsApiError("客户群归属服务暂未启用", status_code=503)
    safe_name = os.path.basename(str(filename or "order_group_links.xlsx")).replace('"', "").replace("\r", "").replace("\n", "") or "order_group_links.xlsx"
    boundary = f"----MHeroOrderLinks{int(time.time() * 1000)}"
    parts: list[bytes] = []
    for k, v in (("actor", actor or ""), ("actor_role", actor_role or "")):
        if v:
            parts.append(
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{k}"\r\n\r\n'
                f"{v}\r\n".encode("utf-8")
            )
    ctype = (
        "text/csv; charset=utf-8"
        if safe_name.lower().endswith(".csv")
        else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    parts.append(
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{safe_name}"\r\n'
        f"Content-Type: {ctype}\r\n\r\n".encode("utf-8")
        + bytes(content)
        + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    body = b"".join(parts)

    headers = _groups_api_headers(json_body=False)
    headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
    req = urllib.request.Request(
        f"{base}/api/v1/groups/import-order-links",
        data=body,
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            parsed = json.loads(raw) if raw else {}
            return parsed if isinstance(parsed, dict) else {}
    except urllib.error.HTTPError as exc:
        err_msg = "导入失败，请稍后重试"
        try:
            err_body = exc.read().decode("utf-8", errors="ignore")
            parsed = json.loads(err_body) if err_body else {}
            if isinstance(parsed, dict) and parsed.get("error"):
                err_msg = str(parsed["error"])
        except Exception:
            pass
        raise GroupsApiError(err_msg, status_code=exc.code) from None
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        raise GroupsApiError("客户群关联服务暂不可用，请稍后重试", status_code=502) from None


def _extract_host_name(host_header: str) -> str:
    raw = str(host_header or "").split(",")[0].strip()
    if not raw:
        return ""
    if "://" in raw:
        raw = urllib.parse.urlparse(raw).netloc or raw
    raw = raw.split("/")[0].strip()
    if raw.startswith("["):
        end = raw.find("]")
        return raw[1:end].lower() if end > 0 else raw.lower()
    return raw.split(":")[0].strip().lower()


def segments_public_base(host_header: str = "") -> str:
    """解析「门店与用户分群」系统访问根地址（优先复用 mhero_auth.store_groups，缺失时优雅降级）。"""
    try:
        from mhero_auth.store_groups import segments_public_base as _sg_base

        return _sg_base(host_header=host_header)
    except Exception:
        pass
    host = _extract_host_name(host_header)
    if host in _LOCAL_DEV_HOSTS:
        groups_url = os.environ.get("MHERO_GROUPS_URL", "").strip()
        if groups_url and groups_url.lower() not in _URL_DISABLED_VALUES:
            clean = groups_url.rstrip("/")
            if clean.endswith("/api/v1/export"):
                clean = clean[: -len("/api/v1/export")].rstrip("/")
            if clean:
                return clean
    pub_base = (os.environ.get("MHERO_PUBLIC_BASE_URL") or "").strip().rstrip("/") or DEFAULT_PUBLIC_BASE_URL
    return f"{pub_base}/segments"


def owner_profile_url(owner_id: str | None, *, host_header: str = "") -> str:
    """构造车主专属档案页直达链接；空值返回空字符串。"""
    try:
        from mhero_auth.store_groups import owner_profile_url as _sg_owner_url

        return _sg_owner_url(owner_id, host_header=host_header)
    except Exception:
        pass
    val = str(owner_id or "").strip()
    if not val:
        return ""
    return f"{segments_public_base(host_header)}/owners/{urllib.parse.quote(val, safe='')}"


def vehicle_profile_url(vin: str | None, *, host_header: str = "") -> str:
    """构造车辆专属档案页直达链接（自动大写标准化）；空值返回空字符串。"""
    try:
        from mhero_auth.store_groups import vehicle_profile_url as _sg_vehicle_url

        return _sg_vehicle_url(vin, host_header=host_header)
    except Exception:
        pass
    val = str(vin or "").strip().upper()
    if not val:
        return ""
    return f"{segments_public_base(host_header)}/vehicles/{urllib.parse.quote(val, safe='')}"


def lookup_vehicles_owners(
    vins: Iterable[str] = (),
    owner_ids: Iterable[str] = (),
    *,
    host_header: str = "",
) -> dict[str, dict[str, Any]]:
    """只读批量反查车辆与车主档案（复用 mhero_auth.store_groups，缺失或异常时优雅降级）。"""
    try:
        from mhero_auth.store_groups import lookup_vehicles_owners as _sg_lookup

        res = _sg_lookup(vins=vins, owner_ids=owner_ids, host_header=host_header)
        if isinstance(res, dict):
            by_owner: dict[str, Any] = {}
            for oid, info in (res.get("by_owner") or {}).items():
                if isinstance(info, dict):
                    item = dict(info)
                    if item.get("phone"):
                        item["phone"] = mask_phone(item["phone"])
                    by_owner[oid] = item
                else:
                    by_owner[oid] = info
            return {
                "by_vin": dict(res.get("by_vin") or {}),
                "by_owner": by_owner,
            }
    except Exception:
        pass
    return {"by_vin": {}, "by_owner": {}}


def _is_groups_disabled() -> bool:
    return os.environ.get("MHERO_GROUPS_DISABLE", "").strip().lower() in ("1", "true", "yes", "on")


def _resolve_groups_db_path() -> Path | None:
    if _is_groups_disabled():
        return None
    env_raw = os.environ.get("MHERO_GROUPS_DB_PATH", "").strip()
    path = Path(env_raw).expanduser() if env_raw else Path(DEFAULT_GROUPS_DB_PATH)
    try:
        return path if path.is_file() else None
    except OSError:
        return None


def _parse_json_list(raw: Any) -> list[Any]:
    if isinstance(raw, list):
        return raw
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        try:
            parsed = json.loads(text)
            return parsed if isinstance(parsed, list) else []
        except ValueError:
            return []
    return []


def _extract_raw_vins(raw: Any) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for item in _parse_json_list(raw):
        if isinstance(item, dict):
            val = str(item.get("vin") or "").strip().upper()
        else:
            val = str(item or "").strip().upper()
        if val and val not in seen:
            seen.add(val)
            out.append(val)
    return out


def _extract_raw_owners(raw: Any) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for item in _parse_json_list(raw):
        if isinstance(item, dict):
            oid = str(item.get("owner_id") or item.get("id") or "").strip()
            name = str(item.get("customer_name") or item.get("name") or "").strip()
        else:
            oid = str(item or "").strip()
            name = ""
        if oid and oid not in seen:
            seen.add(oid)
            out.append((oid, name))
    return out


def _build_entities_for_pair(
    raw_vins: list[str],
    raw_owners: list[tuple[str, str]],
    *,
    by_vin: dict[str, dict[str, Any]],
    by_owner: dict[str, dict[str, Any]],
    host_header: str = "",
) -> dict[str, list[dict[str, str]]]:
    vehicles: list[dict[str, str]] = []
    owners: list[dict[str, str]] = []
    seen_owners: set[str] = set()

    for oid, raw_name in raw_owners:
        if oid in seen_owners:
            continue
        seen_owners.add(oid)
        oinfo = by_owner.get(oid) or {}
        display_name = mask_sensitive_text(str(oinfo.get("customer_name") or "").strip() or raw_name or oid)
        url = str(oinfo.get("owner_url") or "").strip() or owner_profile_url(oid, host_header=host_header)
        owners.append({"owner_id": oid, "name": display_name, "owner_url": url})

    for vin in raw_vins:
        vinfo = by_vin.get(vin) or {}
        v_url = str(vinfo.get("vehicle_url") or "").strip() or vehicle_profile_url(vin, host_header=host_header)
        vehicles.append(
            {
                "vin": vin,
                "plate": str(vinfo.get("plate") or "").strip(),
                "series": str(vinfo.get("series") or "").strip(),
                "model": str(vinfo.get("model") or "").strip(),
                "vehicle_url": v_url,
            }
        )
        p_oid = str(vinfo.get("primary_person_id") or vinfo.get("owner_id") or "").strip()
        if p_oid and p_oid not in seen_owners:
            seen_owners.add(p_oid)
            oinfo = by_owner.get(p_oid) or {}
            display_name = mask_sensitive_text(
                str(oinfo.get("customer_name") or "").strip()
                or str(vinfo.get("primary_person_name") or vinfo.get("owner_name") or "").strip()
                or p_oid
            )
            o_url = (
                str(oinfo.get("owner_url") or "").strip()
                or str(vinfo.get("owner_url") or "").strip()
                or owner_profile_url(p_oid, host_header=host_header)
            )
            owners.append({"owner_id": p_oid, "name": display_name, "owner_url": o_url})

    return {"owners": owners, "vehicles": vehicles}


def enrich_group_rows_entities(rows: list[dict[str, Any]], *, host_header: str = "") -> None:
    """为客户群归属行批量补齐可直达人/车专属页的 `linked_vehicles` 与 `linked_owner_items`。"""
    if not rows:
        return
    extracted: list[tuple[list[str], list[tuple[str, str]]]] = []
    all_vins: list[str] = []
    all_owner_ids: list[str] = []
    seen_vins: set[str] = set()
    seen_oids: set[str] = set()

    for row in rows:
        vins = _extract_raw_vins(row.get("linked_vins") if "linked_vins" in row else row.get("linked_vins_json"))
        owners = _extract_raw_owners(
            row.get("linked_owners") if "linked_owners" in row else row.get("linked_owners_json")
        )
        extracted.append((vins, owners))
        for v in vins:
            if v not in seen_vins:
                seen_vins.add(v)
                all_vins.append(v)
        for oid, _ in owners:
            if oid not in seen_oids:
                seen_oids.add(oid)
                all_owner_ids.append(oid)

    lookup = (
        lookup_vehicles_owners(vins=all_vins, owner_ids=all_owner_ids, host_header=host_header)
        if (all_vins or all_owner_ids)
        else {"by_vin": {}, "by_owner": {}}
    )
    by_vin = lookup.get("by_vin") or {}
    by_owner = lookup.get("by_owner") or {}

    for row, (vins, owners) in zip(rows, extracted):
        for k in ("group_name", "owner_name", "owner_dept", "raw_store", "note"):
            if k in row and row[k] is not None:
                row[k] = mask_optional_text(row[k])
        built = _build_entities_for_pair(
            vins,
            owners,
            by_vin=by_vin,
            by_owner=by_owner,
            host_header=host_header,
        )
        row["linked_vehicles"] = built["vehicles"]
        row["linked_owner_items"] = built["owners"]


def load_groups_entities_map(
    room_ids: Iterable[str],
    *,
    host_header: str = "",
) -> dict[str, dict[str, list[dict[str, str]]]]:
    """按 room_id 批量只读加载客户群关联车主与车辆直链列表（优先 store_groups.sqlite3，次选快照）。"""
    clean_ids: list[str] = []
    seen: set[str] = set()
    for rid in room_ids or ():
        s = str(rid or "").strip()
        if s and s not in seen:
            seen.add(s)
            clean_ids.append(s)
    if not clean_ids or _is_groups_disabled():
        return {}

    raw_by_room: dict[str, tuple[list[str], list[tuple[str, str]]]] = {}
    db_path = _resolve_groups_db_path()
    queried_db = False
    if db_path is not None:
        conn: sqlite3.Connection | None = None
        try:
            uri = f"file:{urllib.parse.quote(str(db_path.resolve()))}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=1.5)
            conn.row_factory = sqlite3.Row
            cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(group_assignments)").fetchall()}
            if "room_id" in cols:
                queried_db = True
                v_col = "linked_vins_json" if "linked_vins_json" in cols else "'[]' AS linked_vins_json"
                o_col = "linked_owners_json" if "linked_owners_json" in cols else "'[]' AS linked_owners_json"
                for i in range(0, len(clean_ids), _SQLITE_CHUNK_SIZE):
                    chunk = clean_ids[i : i + _SQLITE_CHUNK_SIZE]
                    ph = ",".join("?" for _ in chunk)
                    rows = conn.execute(
                        f"SELECT room_id, {v_col}, {o_col} FROM group_assignments WHERE room_id IN ({ph})",
                        chunk,
                    ).fetchall()
                    for row in rows:
                        rid = str(row["room_id"] or "").strip()
                        if not rid:
                            continue
                        raw_by_room[rid] = (
                            _extract_raw_vins(row["linked_vins_json"]),
                            _extract_raw_owners(row["linked_owners_json"]),
                        )
        except (sqlite3.Error, OSError):
            pass
        finally:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass

    # 仅在本地只读 SQLite 库不可用时，才回退检查本地快照中可能携带的关联字段（避免每次页面访问触发额外 HTTP）
    if not queried_db and _resolve_export_path() is not None:
        snap = load_snapshot()
        ga_map = snap.get("group_assignments") if isinstance(snap, dict) else None
        if isinstance(ga_map, dict):
            for rid in clean_ids:
                ga = ga_map.get(rid)
                if not isinstance(ga, dict):
                    continue
                vins = _extract_raw_vins(ga.get("linked_vins") or ga.get("linked_vins_json"))
                owners = _extract_raw_owners(ga.get("linked_owners") or ga.get("linked_owners_json"))
                if vins or owners:
                    raw_by_room[rid] = (vins, owners)

    if not raw_by_room:
        return {}

    all_vins: list[str] = []
    all_oids: list[str] = []
    seen_vins: set[str] = set()
    seen_oids: set[str] = set()
    for vins, owners in raw_by_room.values():
        for v in vins:
            if v not in seen_vins:
                seen_vins.add(v)
                all_vins.append(v)
        for oid, _ in owners:
            if oid not in seen_oids:
                seen_oids.add(oid)
                all_oids.append(oid)

    lookup = (
        lookup_vehicles_owners(vins=all_vins, owner_ids=all_oids, host_header=host_header)
        if (all_vins or all_oids)
        else {"by_vin": {}, "by_owner": {}}
    )
    by_vin = lookup.get("by_vin") or {}
    by_owner = lookup.get("by_owner") or {}

    return {
        rid: _build_entities_for_pair(
            vins,
            owners,
            by_vin=by_vin,
            by_owner=by_owner,
            host_header=host_header,
        )
        for rid, (vins, owners) in raw_by_room.items()
    }


def load_group_entities(room_id: str, *, host_header: str = "") -> dict[str, list[dict[str, str]]]:
    """加载单个客户群的关联车主与关联车辆列表（优先只读 SQLite / 快照，仅在本地库不可用时回退 m-hero-groups API）。"""
    rid = str(room_id or "").strip()
    empty: dict[str, list[dict[str, str]]] = {"owners": [], "vehicles": []}
    if not rid or _is_groups_disabled():
        return empty
    has_local_db = _resolve_groups_db_path() is not None
    by_room = load_groups_entities_map([rid], host_header=host_header)
    if rid in by_room:
        return by_room[rid]
    if has_local_db:
        return empty
    # 仅在本地只读库不可用且显式配置 MHERO_GROUPS_URL 时回退查询 API
    explicit_url = os.environ.get("MHERO_GROUPS_URL", "").strip()
    if explicit_url and explicit_url.lower() not in _URL_DISABLED_VALUES:
        try:
            data = fetch_group_assignments(q=rid, page=1, size=20)
            matched = [r for r in (data.get("rows") or []) if str(r.get("room_id") or "").strip() == rid]
            if matched:
                enrich_group_rows_entities(matched, host_header=host_header)
                return {
                    "owners": list(matched[0].get("linked_owner_items") or []),
                    "vehicles": list(matched[0].get("linked_vehicles") or []),
                }
        except GroupsApiError:
            pass
    return empty
