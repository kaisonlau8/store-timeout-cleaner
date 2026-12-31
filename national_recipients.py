"""企业微信管理「全国收件人」持久化存储、员工目录查询与 BoardUI 管理组件。

安全与隐私约定：
- 绝不在代码中硬编码任何手机号，绝不在日志或前端列表/选择器响应中返回明文或脱敏手机号；
- 首次初始化若持久化文件不存在（且未通过自定义环境变量隔离），自动从同主机既有全国收件人配置预置；
- 写操作采用线程锁 + 文件锁 + 0600 原子替换，支持多进程并发安全读写。
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import re
import tempfile
import threading
import urllib.error
import urllib.request
import uuid
from datetime import datetime
from html import escape
from pathlib import Path
from typing import Any

from privacy_mask import mask_sensitive_text
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent
SHANGHAI = ZoneInfo("Asia/Shanghai")
DEFAULT_STORAGE_PATH = ROOT / "data" / "national_recipients.json"
DEFAULT_CONTACTS_EXPORT = Path("/home/ubuntu/m-hero-run/data/contacts/store_directory.json")
DEFAULT_SEED_CANDIDATES = (
    Path("/home/ubuntu/m-hero-prod/m-hero-vip-custom-alert/config/national_recipients.json"),
    Path("/home/ubuntu/m-hero-prod/mhero_district_form/config/national_recipients.json"),
    ROOT.parent / "m-hero-vip-custom-alert" / "config" / "national_recipients.json",
    ROOT.parent / "报表项目" / "config" / "national_recipients.json",
)

_PHONE_RE = re.compile(r"^1\d{10}$")
_MASKED_PHONE_RE = re.compile(r"^1\d{2}\*{4}\d{4}$")
_LOCKS_GUARD = threading.Lock()
_PATH_LOCKS: dict[str, threading.Lock] = {}


def _now_str() -> str:
    return datetime.now(SHANGHAI).strftime("%Y-%m-%d %H:%M:%S")


def normalize_mobile(raw: Any) -> str:
    s = re.sub(r"[\s\-+]", "", str(raw or "").strip())
    if s.startswith("86") and len(s) == 13:
        s = s[2:]
    return s if _PHONE_RE.fullmatch(s) else ""


def is_phone_like(raw: Any) -> bool:
    s = str(raw or "").strip()
    if not s:
        return False
    return bool(normalize_mobile(s) or _MASKED_PHONE_RE.fullmatch(s))


def _lock_for(path: Path) -> threading.Lock:
    key = str(path.resolve())
    with _LOCKS_GUARD:
        lk = _PATH_LOCKS.get(key)
        if lk is None:
            lk = threading.Lock()
            _PATH_LOCKS[key] = lk
        return lk


def resolve_storage_path(override: str | Path | None = None) -> Path:
    if override is not None:
        return Path(override).expanduser()
    env_p = os.environ.get("CLEANER_NATIONAL_RECIPIENTS_FILE", "").strip()
    if env_p:
        return Path(env_p).expanduser()
    return DEFAULT_STORAGE_PATH


def _resolve_contacts_path(override: str | Path | None = None) -> Path | None:
    if override is not None:
        p = Path(override).expanduser()
        return p if p.is_file() else None
    env_p = os.environ.get("MHERO_CONTACTS_EXPORT_PATH", "").strip()
    if env_p:
        p = Path(env_p).expanduser()
        return p if p.is_file() else None
    if os.environ.get("MHERO_CONTACTS_DISABLE", "").strip().lower() in ("1", "true", "yes"):
        return None
    return DEFAULT_CONTACTS_EXPORT if DEFAULT_CONTACTS_EXPORT.is_file() else None


def _read_store_directory(contacts_path: str | Path | None = None) -> dict[str, Any]:
    path = _resolve_contacts_path(contacts_path)
    if path is None:
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        logger.warning("读取门店通讯录导出文件失败")
        return {}


def _build_contacts_indexes(contacts_path: str | Path | None = None) -> dict[str, Any]:
    payload = _read_store_directory(contacts_path)
    by_phone: dict[str, dict[str, str]] = {}
    by_open_id: dict[str, dict[str, str]] = {}
    by_masked: dict[str, list[str]] = {}
    staff: list[dict[str, str]] = []
    seen_staff: set[str] = set()

    def _register(person: Any, *, role_label: str, region: str, store_name: str) -> None:
        if not isinstance(person, dict):
            return
        name = str(person.get("name") or "").strip()
        phone = normalize_mobile(person.get("phone"))
        open_id = str(person.get("open_id") or "").strip()
        if not name and not open_id and not phone:
            return
        info = {
            "name": name,
            "phone": phone,
            "open_id": open_id,
            "role_label": role_label,
            "region": region,
            "store_name": store_name,
        }
        if phone and (phone not in by_phone or (open_id and not by_phone[phone].get("open_id"))):
            by_phone[phone] = info
        if open_id and (open_id not in by_open_id or (name and not by_open_id[open_id].get("name"))):
            by_open_id[open_id] = info
        if phone and name:
            masked = f"{phone[:3]}****{phone[-4:]}"
            names = by_masked.setdefault(masked, [])
            if name not in names:
                names.append(name)
        dedupe_key = open_id or f"name:{name}:{role_label}:{region}"
        if name and open_id and dedupe_key not in seen_staff:
            seen_staff.add(dedupe_key)
            staff.append(
                {
                    "name": name,
                    "open_id": open_id,
                    "role_label": role_label,
                    "region": region,
                    "store_name": store_name,
                }
            )

    for s in payload.get("stores") or []:
        if not isinstance(s, dict):
            continue
        if str(s.get("status") or "active").lower() == "retired":
            continue
        store_name = str(s.get("name") or "").strip()
        region = str(s.get("region") or "").strip()
        _register(s.get("supervisor"), role_label="区域督导", region=region, store_name="")
        managers = s.get("service_managers")
        if isinstance(managers, list) and managers:
            for mgr in managers:
                _register(mgr, role_label="门店售后负责人", region=region, store_name=store_name)
        else:
            _register(s.get("service_manager"), role_label="门店售后负责人", region=region, store_name=store_name)

    for nr in payload.get("national_recipients") or []:
        _register(nr, role_label="全国收件人", region="", store_name="")

    return {
        "by_phone": by_phone,
        "by_open_id": by_open_id,
        "by_masked": by_masked,
        "staff": staff,
        "raw_national": payload.get("national_recipients") if isinstance(payload.get("national_recipients"), list) else [],
    }


def _fetch_heroclaw_directory() -> list[dict[str, str]]:
    """按需拉取 HeroClaw 权威人员目录（不含手机号）；离线或超时静默返回空。"""
    try:
        from mhero_auth.heroclaw import heroclaw_base_url, heroclaw_service_token

        base = heroclaw_base_url()
        if not base:
            return []
        headers = {"Accept": "application/json"}
        tok = heroclaw_service_token()
        if tok:
            headers["X-MHero-Token"] = tok
        req = urllib.request.Request(f"{base}/api/v1/recipients/directory", headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=1.5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        rows = data.get("items") or data.get("directory") or data.get("recipients") or []
        out: list[dict[str, str]] = []
        for it in rows if isinstance(rows, list) else []:
            if not isinstance(it, dict):
                continue
            name = str(it.get("name") or "").strip()
            oid = str(it.get("open_id") or "").strip()
            if not name or not oid or is_phone_like(name):
                continue
            out.append(
                {
                    "name": name,
                    "open_id": oid,
                    "role_label": str(it.get("role_label") or "").strip(),
                    "region": str(it.get("region") or "").strip(),
                    "store_name": str(it.get("store_name") or "").strip(),
                }
            )
        return out
    except Exception:
        return []


def _stable_id(name: str, open_id: str, phone: str) -> str:
    seed = open_id or phone or name or uuid.uuid4().hex
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:12]
    return f"nr_{digest}"


def _extract_raw_list(data: Any) -> list[dict[str, Any]]:
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        for key in ("recipients", "items", "national_recipients"):
            val = data.get(key)
            if isinstance(val, list):
                return [x for x in val if isinstance(x, dict)]
    return []


class NationalRecipientStore:
    """全国收件人 CRUD 存储，前端零手机号输出，后端投递提供完整 open_id/phone。"""

    def __init__(
        self,
        storage_path: str | Path | None = None,
        *,
        contacts_path: str | Path | None = None,
        seed_paths: tuple[Path, ...] | list[Path] | None = None,
    ) -> None:
        self._explicit_path = Path(storage_path).expanduser() if storage_path is not None else None
        self._contacts_path = contacts_path
        self._seed_paths = tuple(Path(p) for p in seed_paths) if seed_paths is not None else None

    @property
    def path(self) -> Path:
        if self._explicit_path is not None:
            return self._explicit_path
        return resolve_storage_path()

    def _allow_auto_seed(self) -> bool:
        if self._seed_paths is not None:
            return True
        if os.environ.get("CLEANER_NATIONAL_DISABLE_SEED", "").strip().lower() in ("1", "true", "yes"):
            return False
        if self._explicit_path is not None:
            return False
        if os.environ.get("CLEANER_NATIONAL_RECIPIENTS_FILE", "").strip():
            return False
        return True

    def _normalize_item(self, raw: dict[str, Any], indexes: dict[str, Any], *, actor: str = "系统") -> dict[str, Any] | None:
        name = str(raw.get("name") or "").strip()[:60]
        phone = normalize_mobile(raw.get("phone"))
        open_id = str(raw.get("open_id") or "").strip()[:120]
        note = str(raw.get("note") or raw.get("remark") or "").strip()[:120]
        enabled = bool(raw.get("enabled", True))

        if phone and phone in indexes["by_phone"]:
            hit = indexes["by_phone"][phone]
            if not open_id and hit.get("open_id"):
                open_id = hit["open_id"]
            if (not name or is_phone_like(name)) and hit.get("name"):
                name = hit["name"]
        if open_id and open_id in indexes["by_open_id"]:
            hit = indexes["by_open_id"][open_id]
            if (not name or is_phone_like(name)) and hit.get("name"):
                name = hit["name"]
            if not phone and hit.get("phone"):
                phone = hit["phone"]

        if not name or is_phone_like(name):
            return None
        if not open_id and not phone:
            return None

        rid = str(raw.get("id") or "").strip() or _stable_id(name, open_id, phone)
        updated_by = str(raw.get("updated_by") or actor or "系统").strip()
        if is_phone_like(updated_by):
            updated_by = self._resolve_actor_name(updated_by, indexes)
        return {
            "id": rid,
            "name": name,
            "phone": phone,
            "open_id": open_id,
            "note": note,
            "enabled": enabled,
            "updated_at": str(raw.get("updated_at") or _now_str()),
            "updated_by": updated_by or "系统",
        }

    def _resolve_actor_name(self, raw: str, indexes: dict[str, Any]) -> str:
        s = str(raw or "").strip()
        if not s:
            return "管理员"
        ph = normalize_mobile(s)
        if ph and ph in indexes["by_phone"] and indexes["by_phone"][ph].get("name"):
            return indexes["by_phone"][ph]["name"]
        if _MASKED_PHONE_RE.fullmatch(s):
            cands = indexes["by_masked"].get(s) or []
            if len(cands) == 1:
                return cands[0]
        return "管理员" if is_phone_like(s) else s

    def _seed_initial(self, indexes: dict[str, Any]) -> list[dict[str, Any]]:
        if not self._allow_auto_seed():
            return []
        candidates = self._seed_paths if self._seed_paths is not None else DEFAULT_SEED_CANDIDATES
        raw_items: list[dict[str, Any]] = []
        for cand in candidates:
            if cand.is_file():
                try:
                    raw_items.extend(_extract_raw_list(json.loads(cand.read_text(encoding="utf-8"))))
                except Exception:
                    continue
        if indexes.get("raw_national"):
            raw_items.extend(x for x in indexes["raw_national"] if isinstance(x, dict))

        seeded: list[dict[str, Any]] = []
        seen_keys: set[str] = set()
        for raw in raw_items:
            norm = self._normalize_item(raw, indexes, actor="系统")
            if norm is None:
                continue
            dedupe = norm["open_id"] or norm["phone"] or norm["name"]
            if dedupe in seen_keys:
                continue
            seen_keys.add(dedupe)
            seeded.append(norm)
        if seeded:
            try:
                self._write_all(seeded, actor="系统")
            except OSError:
                logger.warning("预置全国收件人落盘失败，保留内存列表")
        return seeded

    def _read_all(self) -> list[dict[str, Any]]:
        indexes = _build_contacts_indexes(self._contacts_path)
        target = self.path
        if not target.is_file():
            return self._seed_initial(indexes)
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
        except Exception:
            logger.warning("读取全国收件人配置失败")
            return []
        items: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for raw in _extract_raw_list(data):
            norm = self._normalize_item(raw, indexes)
            if norm is None or norm["id"] in seen_ids:
                continue
            seen_ids.add(norm["id"])
            items.append(norm)
        return items

    def _write_all(self, items: list[dict[str, Any]], *, actor: str = "管理员") -> list[dict[str, Any]]:
        target = self.path
        target.parent.mkdir(parents=True, exist_ok=True)
        lock_file = target.parent / f".{target.name}.lock"
        with _lock_for(target), open(lock_file, "a", encoding="utf-8") as lkf:
            fcntl.flock(lkf, fcntl.LOCK_EX)
            payload = {
                "updated_at": _now_str(),
                "updated_by": actor or "管理员",
                "recipients": items,
            }
            fd, tmp_name = tempfile.mkstemp(prefix=".nr-", suffix=".tmp", dir=str(target.parent))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(payload, fh, ensure_ascii=False, indent=2)
                    fh.write("\n")
                os.chmod(tmp_name, 0o600)
                os.replace(tmp_name, target)
            except BaseException:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
        return items

    @staticmethod
    def _to_public(item: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": item["id"],
            "name": mask_sensitive_text(item["name"]),
            "note": mask_sensitive_text(item.get("note") or ""),
            "enabled": bool(item.get("enabled", True)),
            "feishu_matched": bool(item.get("open_id")),
            "updated_at": item.get("updated_at") or "",
            "updated_by": mask_sensitive_text(item.get("updated_by") or ""),
        }

    def list_public(self) -> list[dict[str, Any]]:
        return [self._to_public(it) for it in self._read_all()]

    def list_delivery(self) -> list[dict[str, str]]:
        out: list[dict[str, str]] = []
        for it in self._read_all():
            if not it.get("enabled", True):
                continue
            if not it.get("open_id") and not it.get("phone"):
                continue
            out.append(
                {
                    "id": it["id"],
                    "name": it["name"],
                    "role": "national",
                    "phone": it.get("phone") or "",
                    "open_id": it.get("open_id") or "",
                }
            )
        return out

    def list_staff_options(self) -> list[dict[str, str]]:
        indexes = _build_contacts_indexes(self._contacts_path)
        merged: list[dict[str, str]] = []
        seen_oid: set[str] = set()

        def _append(entry: dict[str, str]) -> None:
            oid = str(entry.get("open_id") or "").strip()
            name = str(entry.get("name") or "").strip()
            if not oid or not name or is_phone_like(name) or oid in seen_oid:
                return
            seen_oid.add(oid)
            merged.append(
                {
                    "name": mask_sensitive_text(name),
                    "open_id": oid,
                    "role_label": str(entry.get("role_label") or "").strip(),
                    "region": str(entry.get("region") or "").strip(),
                    "store_name": mask_sensitive_text(str(entry.get("store_name") or "").strip()),
                }
            )

        for entry in _fetch_heroclaw_directory():
            _append(entry)
        for entry in indexes["staff"]:
            _append(entry)
        for item in self._read_all():
            if item.get("open_id"):
                _append(
                    {
                        "name": item["name"],
                        "open_id": item["open_id"],
                        "role_label": "全国收件人",
                        "region": "",
                        "store_name": "",
                    }
                )
        merged.sort(key=lambda x: (x["role_label"] != "全国收件人", x["role_label"] != "区域督导", x["name"]))
        return merged

    def resolve_name(self, raw: Any) -> str:
        s = str(raw or "").strip()
        if not s:
            return "管理员"
        indexes = _build_contacts_indexes(self._contacts_path)
        ph = normalize_mobile(s)
        if ph:
            for item in self._read_all():
                if item.get("phone") == ph and item.get("name"):
                    return item["name"]
            if ph in indexes["by_phone"] and indexes["by_phone"][ph].get("name"):
                return indexes["by_phone"][ph]["name"]
            return "管理员"
        if _MASKED_PHONE_RE.fullmatch(s):
            matches = {
                item["name"]
                for item in self._read_all()
                if item.get("phone") and f"{item['phone'][:3]}****{item['phone'][-4:]}" == s and item.get("name")
            }
            if len(matches) == 1:
                return next(iter(matches))
            cands = indexes["by_masked"].get(s) or []
            if len(cands) == 1:
                return cands[0]
            return "管理员"
        return s

    def upsert(self, payload: dict[str, Any], *, actor: str = "管理员") -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("提交的数据格式无效")
        indexes = _build_contacts_indexes(self._contacts_path)
        actor_name = self.resolve_name(actor)
        items = self._read_all()

        rid = str(payload.get("id") or "").strip()
        name = str(payload.get("name") or "").strip()[:60]
        note = str(payload.get("note") or "").strip()[:120]
        raw_phone = str(payload.get("phone") or "").strip()
        phone = normalize_mobile(raw_phone) if raw_phone else ""
        if raw_phone and not phone:
            raise ValueError("请填写有效的 11 位手机号")
        open_id = str(payload.get("open_id") or "").strip()[:120]

        if not name:
            raise ValueError("请填写收件人姓名")
        if is_phone_like(name):
            raise ValueError("收件人姓名请填写真实姓名，不要填写手机号")

        # 尝试从通讯录目录补全 open_id / phone
        if phone and phone in indexes["by_phone"]:
            hit = indexes["by_phone"][phone]
            if not open_id and hit.get("open_id"):
                open_id = hit["open_id"]
        if open_id and open_id in indexes["by_open_id"]:
            hit = indexes["by_open_id"][open_id]
            if not phone and hit.get("phone"):
                phone = hit["phone"]

        now = _now_str()
        if rid:
            updated = None
            for item in items:
                if item["id"] == rid:
                    item["name"] = name
                    item["note"] = note
                    if "enabled" in payload:
                        item["enabled"] = bool(payload.get("enabled"))
                    if open_id:
                        item["open_id"] = open_id
                    if phone:
                        item["phone"] = phone
                    item["updated_at"] = now
                    item["updated_by"] = actor_name
                    updated = item
                    break
            if updated is None:
                raise KeyError("未找到对应的全国收件人")
            self._write_all(items, actor=actor_name)
            return self._to_public(updated)

        if not open_id and not phone:
            raise ValueError("请从员工目录选择人员，或填写 11 位手机号")

        # 按 open_id 或 phone 去重合并（避免同一人重复添加）
        for item in items:
            if (open_id and item.get("open_id") == open_id) or (phone and item.get("phone") == phone):
                item["name"] = name
                if note:
                    item["note"] = note
                if open_id:
                    item["open_id"] = open_id
                if phone:
                    item["phone"] = phone
                item["enabled"] = bool(payload.get("enabled", True))
                item["updated_at"] = now
                item["updated_by"] = actor_name
                self._write_all(items, actor=actor_name)
                return self._to_public(item)

        new_item = {
            "id": _stable_id(name, open_id, phone),
            "name": name,
            "phone": phone,
            "open_id": open_id,
            "note": note,
            "enabled": bool(payload.get("enabled", True)),
            "updated_at": now,
            "updated_by": actor_name,
        }
        if any(x["id"] == new_item["id"] for x in items):
            new_item["id"] = f"nr_{uuid.uuid4().hex[:12]}"
        items.append(new_item)
        self._write_all(items, actor=actor_name)
        return self._to_public(new_item)

    def toggle(self, rid: str, *, enabled: bool | None = None, actor: str = "管理员") -> dict[str, Any]:
        target_id = str(rid or "").strip()
        actor_name = self.resolve_name(actor)
        items = self._read_all()
        found = None
        for item in items:
            if item["id"] == target_id:
                item["enabled"] = (not bool(item.get("enabled", True))) if enabled is None else bool(enabled)
                item["updated_at"] = _now_str()
                item["updated_by"] = actor_name
                found = item
                break
        if found is None:
            raise KeyError("未找到对应的全国收件人")
        self._write_all(items, actor=actor_name)
        return self._to_public(found)

    def delete(self, rid: str, *, actor: str = "管理员") -> bool:
        target_id = str(rid or "").strip()
        actor_name = self.resolve_name(actor)
        items = self._read_all()
        filtered = [it for it in items if it["id"] != target_id]
        if len(filtered) == len(items):
            return False
        self._write_all(filtered, actor=actor_name)
        return True


def _safe_inline_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False).replace("</", "<\\/")


_NR_CSS = """
html.nr-modal-lock, body.nr-modal-lock { overflow: hidden; }
.nr-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
  padding: 14px 20px;
  background: var(--ant-color-bg-container, #fff);
  border: 1px solid var(--ant-color-split, #ebebeb);
  border-radius: var(--radius-2xl, 16px);
}
.nr-bar-left { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; min-width: 0; flex: 1; }
.nr-bar-title { font: var(--type-body-medium); font-weight: 600; color: var(--color-text-primary, #0a0a0a); white-space: nowrap; }
.nr-bar-count { font: var(--type-caption-1); font-variant-numeric: tabular-nums; color: var(--color-text-secondary, #737373); }
.nr-pills { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
.nr-pill {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  height: 26px;
  padding: 0 10px;
  border-radius: var(--radius-full, 999px);
  background: var(--color-notification-information-background, #dbeafe);
  color: var(--color-button-ghost-foreground, #1447e6);
  font: var(--type-body-2);
  font-weight: 500;
  white-space: nowrap;
}
.nr-pill.is-off {
  background: var(--color-badge-neutral-background, #ebebeb);
  color: var(--color-text-secondary, #737373);
}
.nr-empty { font: var(--type-body-2); color: var(--color-text-secondary, #737373); }
.nr-mask {
  position: fixed;
  inset: 0;
  background: var(--color-overlay, rgba(0, 0, 0, .45));
  z-index: 1400;
  display: none;
  align-items: center;
  justify-content: center;
  padding: 16px;
}
.nr-mask.is-open { display: flex; }
.nr-dialog {
  width: min(620px, calc(100vw - 32px));
  max-height: calc(100dvh - 32px);
  background: var(--ant-color-bg-container, #fff);
  border: 1px solid var(--ant-color-split, #ebebeb);
  border-radius: var(--radius-2-5xl, 20px);
  box-shadow: var(--shadow-lg);
  display: flex;
  flex-direction: column;
  overflow: hidden;
}
.nr-dialog-sm { width: min(420px, calc(100vw - 32px)); }
.nr-head {
  flex-shrink: 0;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 20px 24px 16px;
  border-bottom: 1px solid var(--ant-color-split, #ebebeb);
}
.nr-head h2, .nr-head h3 { margin: 0; font: var(--type-headline); color: var(--color-text-primary, #0a0a0a); }
.nr-body {
  flex: 1 1 auto;
  min-height: 0;
  overflow-y: auto;
  overscroll-behavior: contain;
  padding: 24px;
  display: flex;
  flex-direction: column;
  gap: 16px;
}
.nr-foot {
  flex-shrink: 0;
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 10px;
  padding: 14px 24px;
  border-top: 1px solid var(--ant-color-split, #ebebeb);
  background: var(--ant-color-bg-container, #fff);
}
.nr-search-box { position: relative; display: flex; flex-direction: column; gap: 8px; }
.nr-staff-list {
  max-height: 180px;
  overflow-y: auto;
  overscroll-behavior: contain;
  border: 1px solid var(--ant-color-split, #ebebeb);
  border-radius: var(--radius-2lg, 10px);
  background: var(--ant-color-bg-container, #fff);
}
.nr-staff-opt {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 8px 12px;
  border-bottom: 1px solid var(--ant-color-split, #ebebeb);
}
.nr-staff-opt:last-child { border-bottom: 0; }
.nr-staff-meta { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; min-width: 0; }
.nr-staff-name { font: var(--type-body-medium); color: var(--color-text-primary, #0a0a0a); }
.nr-staff-sub { font: var(--type-caption-1); color: var(--color-text-secondary, #737373); }
.nr-ext-details {
  border: 1px solid var(--ant-color-split, #ebebeb);
  border-radius: var(--radius-2lg, 10px);
  padding: 10px 14px;
}
.nr-ext-details > summary {
  cursor: pointer;
  list-style: none;
  font: var(--type-body-medium);
  color: var(--color-button-ghost-foreground, #1447e6);
}
.nr-ext-details > summary::-webkit-details-marker { display: none; }
.nr-ext-form {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 10px;
  margin-top: 12px;
}
.nr-ext-form .nr-ext-full { grid-column: 1 / -1; display: flex; gap: 10px; align-items: center; }
.nr-list { display: flex; flex-direction: column; gap: 8px; }
.nr-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
  padding: 10px 14px;
  border: 1px solid var(--ant-color-split, #ebebeb);
  border-radius: var(--radius-2lg, 10px);
}
.nr-row-main { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; min-width: 0; flex: 1; }
.nr-row-name { font: var(--type-body-medium); font-weight: 600; color: var(--color-text-primary, #0a0a0a); }
.nr-row-note { font: var(--type-caption-1); color: var(--color-text-secondary, #737373); }
.nr-row-ops { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
.nr-edit-row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  width: 100%;
  margin-top: 8px;
  padding-top: 8px;
  border-top: 1px solid var(--ant-color-split, #ebebeb);
}
.nr-edit-row .ant-input { flex: 1; min-width: 120px; }
@media (max-width: 560px) {
  .nr-ext-form { grid-template-columns: 1fr; }
  .nr-body { padding: 20px; }
}
"""

_NR_JS = """
(function(){
  var root = document.getElementById('nr-manager-bar');
  if (!root) return;
  var state = JSON.parse(document.getElementById('nr-init-data').textContent || '{}');
  var items = Array.isArray(state.items) ? state.items : [];
  var staffOptions = Array.isArray(state.staff_options) ? state.staff_options : [];
  var canEdit = !!state.can_edit;
  var editingId = null;
  var pendingDelete = null;

  var pillsEl = document.getElementById('nr-bar-pills');
  var countEl = document.getElementById('nr-bar-count');
  var modal = document.getElementById('nr-modal');
  var delModal = document.getElementById('nr-del-confirm');
  var listEl = document.getElementById('nr-list');
  var searchEl = document.getElementById('nr-staff-search');
  var staffEl = document.getElementById('nr-staff-list');

  function esc(v) {
    return String(v == null ? '' : v).replace(/[&<>"']/g, function(ch){
      return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch];
    });
  }
  function toast(kind, msg) {
    if (window.MheroFeedback && typeof window.MheroFeedback.toast === 'function') {
      window.MheroFeedback.toast(msg, kind);
      return;
    }
    if (window.AntdFeedback && window.AntdFeedback.message) {
      window.AntdFeedback.message(kind, msg);
    }
  }
  function syncLock() {
    var anyOpen = (modal && modal.classList.contains('is-open')) || (delModal && delModal.classList.contains('is-open'));
    document.documentElement.classList.toggle('nr-modal-lock', !!anyOpen);
    document.body.classList.toggle('nr-modal-lock', !!anyOpen);
  }
  function renderBar() {
    var enabled = items.filter(function(x){ return x.enabled; });
    if (countEl) countEl.textContent = enabled.length + ' 人启用';
    if (!pillsEl) return;
    if (!items.length) {
      pillsEl.innerHTML = '<span class="nr-empty">未配置</span>';
      return;
    }
    pillsEl.innerHTML = items.map(function(it){
      return '<span class="nr-pill' + (it.enabled ? '' : ' is-off') + '">' + esc(it.name) + (it.enabled ? '' : '（已停用）') + '</span>';
    }).join('');
  }
  function renderStaff() {
    if (!staffEl) return;
    var q = (searchEl ? searchEl.value : '').trim().toLowerCase();
    var existingNames = {};
    items.forEach(function(it){ existingNames[it.name] = true; });
    var matched = staffOptions.filter(function(st){
      if (!q) return true;
      return (st.name + ' ' + st.role_label + ' ' + st.region + ' ' + st.store_name).toLowerCase().indexOf(q) >= 0;
    }).slice(0, 30);
    if (!matched.length) {
      staffEl.innerHTML = '<div class="nr-staff-opt"><span class="nr-staff-sub">无匹配人员</span></div>';
      return;
    }
    staffEl.innerHTML = matched.map(function(st){
      var meta = [st.role_label, st.region, st.store_name].filter(Boolean).join(' · ');
      var added = !!existingNames[st.name];
      return '<div class="nr-staff-opt">' +
        '<div class="nr-staff-meta"><span class="nr-staff-name">' + esc(st.name) + '</span>' +
        (meta ? '<span class="nr-staff-sub">' + esc(meta) + '</span>' : '') + '</div>' +
        '<button type="button" class="ant-btn ant-btn-sm' + (added ? '' : ' ant-btn-primary') + '" data-nr-add="' + esc(st.open_id) + '" data-nr-name="' + esc(st.name) + '">' + (added ? '已添加' : '添加') + '</button>' +
        '</div>';
    }).join('');
  }
  function renderList() {
    if (!listEl) return;
    if (!items.length) {
      listEl.innerHTML = '<div class="nr-empty">暂无全国收件人</div>';
      return;
    }
    listEl.innerHTML = items.map(function(it){
      var matchTag = it.feishu_matched
        ? '<span class="ant-tag ant-tag-success">飞书已匹配</span>'
        : '<span class="ant-tag">待匹配</span>';
      var stTag = it.enabled
        ? '<span class="ant-tag ant-tag-processing">启用</span>'
        : '<span class="ant-tag">停用</span>';
      var editBlock = '';
      if (canEdit && editingId === it.id) {
        editBlock = '<div class="nr-edit-row">' +
          '<input type="text" class="ant-input" data-nr-edit-name value="' + esc(it.name) + '" placeholder="姓名" maxlength="60">' +
          '<input type="text" class="ant-input" data-nr-edit-note value="' + esc(it.note || '') + '" placeholder="备注（可选）" maxlength="120">' +
          '<button type="button" class="ant-btn ant-btn-sm ant-btn-primary" data-nr-save="' + esc(it.id) + '">保存</button>' +
          '<button type="button" class="ant-btn ant-btn-sm" data-nr-cancel-edit>取消</button>' +
          '</div>';
      }
      var ops = canEdit ? (
        '<div class="nr-row-ops">' +
        '<button type="button" class="ant-btn ant-btn-sm" data-nr-edit="' + esc(it.id) + '">编辑</button>' +
        '<button type="button" class="ant-btn ant-btn-sm" data-nr-toggle="' + esc(it.id) + '">' + (it.enabled ? '停用' : '启用') + '</button>' +
        '<button type="button" class="ant-btn ant-btn-sm ant-btn-danger" data-nr-del="' + esc(it.id) + '">删除</button>' +
        '</div>'
      ) : '';
      return '<div class="nr-row" data-nr-row="' + esc(it.id) + '">' +
        '<div class="nr-row-main">' +
        '<span class="nr-row-name">' + esc(it.name) + '</span>' +
        matchTag + stTag +
        (it.note ? '<span class="nr-row-note">' + esc(it.note) + '</span>' : '') +
        '</div>' + ops + editBlock + '</div>';
    }).join('');
  }
  async function api(url, body, method) {
    var init = { method: method || (body ? 'POST' : 'GET'), credentials: 'same-origin' };
    if (body !== undefined) {
      init.headers = { 'Content-Type': 'application/json' };
      init.body = JSON.stringify(body);
    }
    var resp = await fetch(url, init);
    var data = {};
    try { data = await resp.json(); } catch (_e) {}
    if (!resp.ok || data.ok === false) throw new Error(data.error || ('请求失败 ' + resp.status));
    return data;
  }
  async function refreshFromServer() {
    try {
      var data = await api("/api/national-recipients");
      if (Array.isArray(data.items)) items = data.items;
      if (Array.isArray(data.staff_options)) staffOptions = data.staff_options;
      renderBar();
      renderList();
      renderStaff();
    } catch (_e) {}
  }
  function openModal() {
    if (!modal) return;
    editingId = null;
    modal.classList.add('is-open');
    syncLock();
    renderList();
    renderStaff();
    refreshFromServer();
  }
  function closeModal() {
    if (!modal) return;
    modal.classList.remove('is-open');
    editingId = null;
    syncLock();
  }
  function openDelConfirm(item) {
    pendingDelete = item;
    var titleEl = document.getElementById('nr-del-title');
    if (titleEl) titleEl.textContent = '确认移除「' + item.name + '」？';
    delModal.classList.add('is-open');
    syncLock();
  }
  function closeDelConfirm() {
    pendingDelete = null;
    delModal.classList.remove('is-open');
    syncLock();
  }

  var openBtn = document.getElementById('nr-open-btn');
  if (openBtn) openBtn.addEventListener('click', openModal);
  var closeBtn = document.getElementById('nr-close-btn');
  if (closeBtn) closeBtn.addEventListener('click', closeModal);
  var doneBtn = document.getElementById('nr-done-btn');
  if (doneBtn) doneBtn.addEventListener('click', closeModal);
  if (modal) modal.addEventListener('click', function(e){ if (e.target === modal) closeModal(); });

  var delCancel = document.getElementById('nr-del-cancel');
  if (delCancel) delCancel.addEventListener('click', closeDelConfirm);
  var delOk = document.getElementById('nr-del-ok');
  if (delOk) delOk.addEventListener('click', async function(){
    if (!pendingDelete) return;
    var target = pendingDelete;
    try {
      var res = await api("/api/national-recipients/" + encodeURIComponent(target.id) + "/delete", {}, 'POST');
      items = res.items || [];
      closeDelConfirm();
      renderBar();
      renderList();
      renderStaff();
      toast('success', '已移除 ' + target.name);
    } catch (err) {
      toast('error', err.message || '移除失败');
    }
  });
  if (delModal) delModal.addEventListener('click', function(e){ if (e.target === delModal) closeDelConfirm(); });

  if (searchEl) searchEl.addEventListener('input', renderStaff);
  if (staffEl) staffEl.addEventListener('click', async function(e){
    var btn = e.target.closest('[data-nr-add]');
    if (!btn) return;
    try {
      var res = await api("/api/national-recipients", {
        name: btn.getAttribute('data-nr-name') || '',
        open_id: btn.getAttribute('data-nr-add') || ''
      }, 'POST');
      items = res.items || [];
      renderBar();
      renderList();
      renderStaff();
      toast('success', '已添加 ' + (res.item ? res.item.name : ''));
    } catch (err) {
      toast('error', err.message || '添加失败');
    }
  });

  var extForm = document.getElementById('nr-ext-form');
  if (extForm) extForm.addEventListener('submit', async function(e){
    e.preventDefault();
    var nameInput = document.getElementById('nr-ext-name');
    var phoneInput = document.getElementById('nr-ext-phone');
    var noteInput = document.getElementById('nr-ext-note');
    try {
      var res = await api("/api/national-recipients", {
        name: (nameInput.value || '').trim(),
        phone: (phoneInput.value || '').trim(),
        note: (noteInput.value || '').trim()
      }, 'POST');
      items = res.items || [];
      nameInput.value = '';
      phoneInput.value = '';
      noteInput.value = '';
      renderBar();
      renderList();
      renderStaff();
      toast('success', '已添加 ' + (res.item ? res.item.name : ''));
    } catch (err) {
      toast('error', err.message || '添加失败');
    }
  });

  if (listEl) listEl.addEventListener('click', async function(e){
    var editBtn = e.target.closest('[data-nr-edit]');
    if (editBtn) {
      editingId = editBtn.getAttribute('data-nr-edit');
      renderList();
      return;
    }
    if (e.target.closest('[data-nr-cancel-edit]')) {
      editingId = null;
      renderList();
      return;
    }
    var saveBtn = e.target.closest('[data-nr-save]');
    if (saveBtn) {
      var rid = saveBtn.getAttribute('data-nr-save');
      var row = saveBtn.closest('[data-nr-row]');
      var nameVal = row.querySelector('[data-nr-edit-name]').value.trim();
      var noteVal = row.querySelector('[data-nr-edit-note]').value.trim();
      try {
        var res = await api("/api/national-recipients", { id: rid, name: nameVal, note: noteVal }, 'POST');
        items = res.items || [];
        editingId = null;
        renderBar();
        renderList();
        renderStaff();
        toast('success', '已更新');
      } catch (err) {
        toast('error', err.message || '更新失败');
      }
      return;
    }
    var tgBtn = e.target.closest('[data-nr-toggle]');
    if (tgBtn) {
      var tid = tgBtn.getAttribute('data-nr-toggle');
      try {
        var res2 = await api("/api/national-recipients/" + encodeURIComponent(tid) + "/toggle", {}, 'POST');
        items = res2.items || [];
        renderBar();
        renderList();
        toast('success', res2.item && res2.item.enabled ? '已启用' : '已停用');
      } catch (err) {
        toast('error', err.message || '操作失败');
      }
      return;
    }
    var delBtn = e.target.closest('[data-nr-del]');
    if (delBtn) {
      var did = delBtn.getAttribute('data-nr-del');
      var target = items.find(function(x){ return x.id === did; });
      if (target) openDelConfirm(target);
    }
  });

  document.addEventListener('keydown', function(e){
    if (e.key !== 'Escape') return;
    if (delModal && delModal.classList.contains('is-open')) closeDelConfirm();
    else if (modal && modal.classList.contains('is-open')) closeModal();
  });

  renderBar();
})();
"""


def render_national_recipients_panel(store: NationalRecipientStore, *, can_edit: bool = True) -> str:
    """渲染注入 /notifications 顶部的「全国收件人」精简管理栏与配置弹窗（界面零手机号）。"""
    items = store.list_public()
    staff_options = store.list_staff_options() if can_edit else []
    init_json = _safe_inline_json({"can_edit": bool(can_edit), "items": items, "staff_options": staff_options})
    manage_btn = (
        '<button type="button" class="ant-btn" id="nr-open-btn">'
        '<svg class="ai" aria-hidden="true"><use href="#i-team"/></svg>管理全国收件人</button>'
        if can_edit
        else ""
    )
    add_controls = (
        """
        <div class="nr-search-box">
          <input type="search" id="nr-staff-search" class="ant-input" placeholder="按姓名、区域或门店搜索添加" autocomplete="off">
          <div class="nr-staff-list" id="nr-staff-list"></div>
        </div>
        <details class="nr-ext-details">
          <summary>+ 添加其他人员</summary>
          <form class="nr-ext-form" id="nr-ext-form" novalidate>
            <input type="text" id="nr-ext-name" class="ant-input" placeholder="姓名" maxlength="60" required>
            <input type="tel" id="nr-ext-phone" class="ant-input" placeholder="11 位手机号" maxlength="20" required>
            <div class="nr-ext-full">
              <input type="text" id="nr-ext-note" class="ant-input" placeholder="备注（可选）" maxlength="120" style="flex:1">
              <button type="submit" class="ant-btn ant-btn-primary">添加</button>
            </div>
          </form>
        </details>
        """
        if can_edit
        else ""
    )
    return f"""
<style>{_NR_CSS}</style>
<section class="nr-bar" id="nr-manager-bar" aria-label="全国收件人">
  <div class="nr-bar-left">
    <span class="nr-bar-title">全国收件人</span>
    <span class="nr-bar-count" id="nr-bar-count">{sum(1 for x in items if x.get('enabled'))} 人启用</span>
    <div class="nr-pills" id="nr-bar-pills"></div>
  </div>
  {manage_btn}
</section>
<div class="nr-mask nr-modal-backdrop" id="nr-modal" role="dialog" aria-modal="true" aria-labelledby="nr-modal-title">
  <div class="nr-dialog">
    <div class="nr-head">
      <h2 id="nr-modal-title">全国收件人</h2>
      <button type="button" class="ds-close" id="nr-close-btn" aria-label="关闭"><svg class="ai" aria-hidden="true"><use href="#i-close"/></svg></button>
    </div>
    <div class="nr-body">
      {add_controls}
      <div class="nr-list" id="nr-list"></div>
    </div>
    <div class="nr-foot">
      <button type="button" class="ant-btn ant-btn-primary" id="nr-done-btn">完成</button>
    </div>
  </div>
</div>
<div class="nr-mask nr-modal-backdrop" id="nr-del-confirm" role="dialog" aria-modal="true" aria-labelledby="nr-del-title">
  <div class="nr-dialog nr-dialog-sm">
    <div class="nr-head">
      <h2 id="nr-del-title">确认移除？</h2>
    </div>
    <div class="nr-body">移除后该成员将不再接收全国汇总通知与待办。</div>
    <div class="nr-foot">
      <button type="button" class="ant-btn" id="nr-del-cancel">取消</button>
      <button type="button" class="ant-btn ant-btn-danger-filled" id="nr-del-ok">确认移除</button>
    </div>
  </div>
</div>
<script id="nr-init-data" type="application/json">{init_json}</script>
<script>{_NR_JS}</script>
"""
