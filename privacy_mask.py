"""企业微信管理对外敏感信息脱敏入口（仅脱敏 11 位手机号与 18 位身份证号，其余业务数据不做脱敏）。

优先复用全平台共享底座 `mhero_auth.privacy.{mask_phone, mask_id_card, mask_sensitive_text, mask_sensitive_obj}`；
若离线测试未挂载 `mhero_auth`，自动回退至完全同口径的标准库正则实现。
"""

from __future__ import annotations

import re
from typing import Any, Iterable

_PHONE_RE = re.compile(
    r"(?<![0-9A-Za-z])"
    r"(?:\(\+?86\)\s*|\+?86[\s-]?)?"
    r"(1[3-9]\d)[\s-]?\d{4}[\s-]?(\d{4})"
    r"(?![0-9A-Za-z])"
)
_EXPLICIT_ID_CARD_RE = re.compile(r"^\d{17}[\dXx]$")
_MASKED_ID_CARD_RE = re.compile(r"^\d{6}\*{6,8}\d{3}[\dXx]$")
_ID_CARD_TEXT_RE = re.compile(
    r"(?<![0-9A-Za-z])"
    r"([1-9]\d{5})"
    r"((?:18|19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01]))"
    r"(\d{3}[\dXx])"
    r"(?![0-9A-Za-z])"
)


def _fallback_mask_phone(value: Any) -> str:
    if value is None:
        return ""
    raw = str(value).strip()
    if not raw:
        return ""
    return _PHONE_RE.sub(r"\1****\2", raw)


def _fallback_mask_id_card(value: Any) -> str:
    if value is None:
        return ""
    raw = str(value).strip()
    if not raw:
        return ""
    if _MASKED_ID_CARD_RE.fullmatch(raw):
        return raw
    if _EXPLICIT_ID_CARD_RE.fullmatch(raw):
        return f"{raw[:6]}********{raw[-4:]}"
    compact = re.sub(r"[\s-]+", "", raw)
    if len(raw) <= 22 and _EXPLICIT_ID_CARD_RE.fullmatch(compact):
        return f"{compact[:6]}********{compact[-4:]}"
    return _fallback_mask_sensitive_text(raw)


def _fallback_mask_sensitive_text(value: Any) -> str:
    if value is None:
        return ""
    text = str(value)
    if not text:
        return ""
    text = _ID_CARD_TEXT_RE.sub(r"\1********\3", text)
    text = _PHONE_RE.sub(r"\1****\2", text)
    return text


def mask_phone(value: Any) -> str:
    try:
        from mhero_auth.privacy import mask_phone as _mp

        return _mp(value)
    except Exception:
        return _fallback_mask_phone(value)


def mask_id_card(value: Any) -> str:
    try:
        from mhero_auth.privacy import mask_id_card as _mid

        return _mid(value)
    except Exception:
        return _fallback_mask_id_card(value)


def mask_sensitive_text(value: Any) -> str:
    try:
        from mhero_auth.privacy import mask_sensitive_text as _mst

        return _mst(value)
    except Exception:
        return _fallback_mask_sensitive_text(value)


def mask_sensitive_obj(obj: Any, *, skip_keys: Iterable[str] = ()) -> Any:
    try:
        from mhero_auth.privacy import mask_sensitive_obj as _mso

        return _mso(obj, skip_keys=skip_keys)
    except Exception:
        skip_set = {str(k) for k in (skip_keys or ())}
        if isinstance(obj, str):
            return _fallback_mask_sensitive_text(obj)
        if isinstance(obj, dict):
            return {
                k: (v if str(k) in skip_set else mask_sensitive_obj(v, skip_keys=skip_set))
                for k, v in obj.items()
            }
        if isinstance(obj, list):
            return [mask_sensitive_obj(item, skip_keys=skip_set) for item in obj]
        if isinstance(obj, tuple):
            return tuple(mask_sensitive_obj(item, skip_keys=skip_set) for item in obj)
        return obj


def mask_optional_text(value: Any) -> Any:
    """保留 None 原值，对非空文本执行 mask_sensitive_text。"""
    if value is None:
        return None
    return mask_sensitive_text(value)
