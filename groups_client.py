"""统一门店与用户分群（m-hero-groups）只读客户端（标准库零依赖）。

供超时统计系统在 SCRM 同步、历史数据清洗、页面按分群筛选时引用单一权威门店主目录：
- 优先读取本地原子导出 JSON（`MHERO_GROUPS_EXPORT_PATH`），按 mtime 自动热更新；
- 次选 HTTP `/api/v1/export`（`MHERO_GROUPS_URL` + 可选 `MHERO_GROUPS_TOKEN`）；
- 未配置时（如离线单元测试）返回未就绪状态，不阻断原流程。
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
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
    "mtime": -1.0,
    "fetched_at": 0.0,
    "payload": {},
    "idx": {},
}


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
    for s in stores:
        code = str(s.get("code") or "").strip()
        name = str(s.get("name") or "").strip()
        if not code:
            continue
        by_code[code] = s
        if name:
            by_name[name] = s
            by_norm[normalize_store_name(name)] = s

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
        "raw_mappings": raw_mappings,
        "norm_mappings": norm_mappings,
        "code_mappings": code_mappings,
        "group_assignments": payload.get("group_assignments") or {},
        "seg_by_slug": seg_by_slug,
    }


def reset_cache() -> None:
    _CACHE.update({"path": None, "mtime": -1.0, "fetched_at": 0.0, "payload": {}, "idx": {}})


def load_snapshot(*, force: bool = False) -> dict[str, Any]:
    path = _resolve_export_path()
    if path is not None:
        try:
            mtime = path.stat().st_mtime
            if not force and _CACHE["payload"] and _CACHE["path"] == path and _CACHE["mtime"] == mtime:
                return _CACHE["payload"]
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("stores"):
                _CACHE["path"] = path
                _CACHE["mtime"] = mtime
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
