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
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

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
        if name:
            by_name[name] = s
            by_norm[normalize_store_name(name)] = s
        for raw_alias in (s.get("aliases") or []):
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
    seg_by_slug = {str(seg.get("slug") or ""): seg for seg in segments if seg.get("slug")}
    return {
        "by_code": by_code,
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
    if key in by_code:
        st = by_code[key]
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
    return list(snap.get("segments") or [])


def segment_store_names(slug: str) -> set[str]:
    if not slug or not is_available():
        return set()
    idx = _CACHE["idx"]
    seg = idx.get("seg_by_slug", {}).get(str(slug).strip())
    if not seg:
        return set()
    by_code = idx["by_code"]
    return {
        str(by_code[c]["name"]).strip()
        for c in (seg.get("store_codes") or [])
        if c in by_code and by_code[c].get("name")
    }


def canonical_store_codes_by_name() -> dict[str, str]:
    if not is_available():
        return {}
    return {
        str(st["name"]).strip(): str(st["code"]).strip()
        for st in _CACHE["idx"]["by_code"].values()
        if st.get("name") and st.get("code")
    }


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
    return {
        "total": int(data.get("total") or 0),
        "page": int(data.get("page") or page),
        "size": int(data.get("size") or size),
        "rows": list(data.get("rows") or []),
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
