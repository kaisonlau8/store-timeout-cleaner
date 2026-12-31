"""飞书群文本发送。仅显式发送入口调用，不落盘凭证、不重试消息。"""

import json
import os
import urllib.error
import urllib.request
from pathlib import Path

from scrm_sync import load_dotenv

load_dotenv(str(Path(__file__).resolve().parent / ".env"))
load_dotenv(str(Path(__file__).resolve().parent.parent / "NSS_Questionnaire_Reminder" / ".env"))

BASE_URL = "https://open.feishu.cn/open-apis"


def _post(path, payload, token=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(
        BASE_URL + path, data=json.dumps(payload, ensure_ascii=False).encode(),
        headers=headers, method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            result = json.load(response)
    except (OSError, ValueError):
        raise RuntimeError("飞书请求失败（未记录请求或响应中的凭证）") from None
    if result.get("code") != 0:
        raise RuntimeError("飞书接口返回失败")
    return result


def _tenant_token():
    app_id = os.environ.get("FEISHU_APP_ID") or os.environ.get("APP_ID")
    secret = os.environ.get("FEISHU_APP_SECRET") or os.environ.get("APP_SECRET")
    if not app_id or not secret:
        raise RuntimeError("缺少飞书应用环境变量")
    return _post("/auth/v3/tenant_access_token/internal", {
        "app_id": app_id, "app_secret": secret,
    })["tenant_access_token"]


def _heroclaw():
    try:
        from mhero_auth.heroclaw import HeroClawClient, is_heroclaw_enabled

        if is_heroclaw_enabled():
            return HeroClawClient("cleaner")
    except Exception:
        return None
    return None


def send_chat_text(chat_id, text, *, title=None, action_url="", action_label="", event_type="", buttons=None):
    if not chat_id or not chat_id.strip():
        raise ValueError("缺少飞书 chat_id")
    hc = _heroclaw()
    if hc is not None:
        resp = hc.send_chat_text(
            chat_id.strip(),
            str(text or ""),
            title=str(title or text or "")[:80],
            event_type=str(event_type or ""),
            action_url=str(action_url or ""),
            action_label=str(action_label or ""),
            buttons=buttons,
        )
        if not resp.get("ok"):
            raise RuntimeError(resp.get("error") or "飞书群消息推送失败")
        return {"message_id": resp.get("external_id") or resp.get("message_id") or ""}
    body_text = str(text or "")
    if buttons:
        try:
            from mhero_auth.heroclaw import format_buttons_fallback_text

            body_text = format_buttons_fallback_text("", body_text, buttons)
        except Exception:
            pass
    else:
        url = str(action_url or "").strip()
        label = str(action_label or "").strip() or "前往查看"
        if url and url not in body_text:
            body_text = f"{body_text.rstrip()}\n{label}：{url}" if body_text.strip() else f"{label}：{url}"
    return _post("/im/v1/messages?receive_id_type=chat_id", {
        "receive_id": chat_id.strip(), "msg_type": "text",
        "content": json.dumps({"text": body_text}, ensure_ascii=False),
    }, _tenant_token()).get("data") or {}


def send_chat_card(chat_id, card, *, title=None, action_url="", action_label="", event_type="", buttons=None):
    """发送 interactive 消息卡片（msg_type=interactive）。card 为卡片 JSON 对象。"""
    if not chat_id or not chat_id.strip():
        raise ValueError("缺少飞书 chat_id")
    if not isinstance(card, dict):
        raise ValueError("飞书卡片必须是对象")
    hc = _heroclaw()
    if hc is not None:
        resolved_title = (
            title
            or ((card.get("header") or {}).get("title") or {}).get("content")
            or "拉群覆盖周报"
        )
        resp = hc.send_chat_card(
            chat_id.strip(),
            card,
            title=str(resolved_title),
            event_type=str(event_type or ""),
            action_url=str(action_url or ""),
            action_label=str(action_label or ""),
            buttons=buttons,
        )
        if not resp.get("ok"):
            raise RuntimeError(resp.get("error") or "飞书群卡片推送失败")
        return {"message_id": resp.get("external_id") or resp.get("message_id") or ""}
    card_to_send = card
    url = str(action_url or "").strip()
    if buttons or url:
        try:
            from mhero_auth.heroclaw import ensure_card_action_button

            card_to_send = ensure_card_action_button(
                card, url, str(action_label or "").strip() or "前往查看", buttons=buttons
            )
        except Exception:
            card_to_send = card
    return _post("/im/v1/messages?receive_id_type=chat_id", {
        "receive_id": chat_id.strip(),
        "msg_type": "interactive",
        "content": json.dumps(card_to_send, ensure_ascii=False),
    }, _tenant_token()).get("data") or {}
