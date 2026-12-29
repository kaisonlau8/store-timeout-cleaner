"""全国收件人 CRUD、零手机号界面输出与周报/督办端到端投递测试。"""

from __future__ import annotations

import io
import json
import re
import subprocess
from types import SimpleNamespace

import pytest
from flask import g

import app as stc_app
import feishu_client as fc
import weekly_report as wr
from mhero_auth.heroclaw import NotifyConfigStore
from national_recipients import NationalRecipientStore

WEEK = "2026-10-19"


def _write_contacts(path):
    path.write_text(
        json.dumps(
            {
                "stores": [
                    {
                        "code": "S001",
                        "name": "武汉光谷店",
                        "region": "华中区",
                        "status": "active",
                        "service_managers": [
                            {"name": "张店长", "phone": "13800001111", "open_id": "ou_mgr_1"}
                        ],
                        "supervisor": {"name": "李督导", "phone": "13800002222", "open_id": "ou_sup_1"},
                    }
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def test_national_recipients_auto_seed_and_no_phone_leak(tmp_path):
    contacts_file = tmp_path / "store_directory.json"
    _write_contacts(contacts_file)
    seed_file = tmp_path / "seed_national.json"
    seed_file.write_text(
        json.dumps(
            {
                "recipients": [
                    {"name": "余飞", "phone": "13911112222", "open_id": "ou_yufei"},
                    {"name": "李督导", "phone": "13800002222", "open_id": ""},
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    target = tmp_path / "national_recipients.json"
    store = NationalRecipientStore(target, contacts_path=contacts_file, seed_paths=[seed_file])
    pub = store.list_public()
    assert len(pub) == 2
    by_name = {it["name"]: it for it in pub}
    assert by_name["余飞"]["feishu_matched"] is True
    assert by_name["李督导"]["feishu_matched"] is True  # 自动从 store_directory 补全 open_id
    for it in pub:
        assert "phone" not in it
        assert "13911112222" not in json.dumps(it, ensure_ascii=False)
        assert "13800002222" not in json.dumps(it, ensure_ascii=False)

    delivery = store.list_delivery()
    assert {(d["name"], d["role"], d["open_id"]) for d in delivery} == {
        ("余飞", "national", "ou_yufei"),
        ("李督导", "national", "ou_sup_1"),
    }
    staff_opts = store.list_staff_options()
    yufei_opt = next(x for x in staff_opts if x["name"] == "余飞")
    assert yufei_opt["role_label"] == "全国收件人"
    assert yufei_opt["region"] == ""
    assert yufei_opt["store_name"] == ""


def test_national_recipients_crud_api_rbac_and_ui(tmp_path, monkeypatch):
    contacts_file = tmp_path / "store_directory.json"
    _write_contacts(contacts_file)
    nr_file = tmp_path / "national_recipients.json"
    rules_file = tmp_path / "cleaner_rules.json"

    monkeypatch.setenv("MHERO_CONTACTS_EXPORT_PATH", str(contacts_file))
    monkeypatch.setenv("CLEANER_NATIONAL_RECIPIENTS_FILE", str(nr_file))
    monkeypatch.setenv("CLEANER_NOTIFY_RULES_FILE", str(rules_file))
    monkeypatch.delenv("MHERO_HEROCLAW_URL", raising=False)
    monkeypatch.setattr(stc_app, "_national_recipients_store", NationalRecipientStore(nr_file, contacts_path=contacts_file))
    if stc_app._cleaner_notify_store is not None:
        monkeypatch.setattr(stc_app._cleaner_notify_store, "path", rules_file)

    client = stc_app.app.test_client()

    # 1) 初始 GET 返回员工目录（无手机号）
    r0 = client.get("/api/national-recipients")
    assert r0.status_code == 200
    d0 = r0.get_json()
    assert d0["ok"] is True and d0["items"] == []
    assert any(st["name"] == "李督导" and st["open_id"] == "ou_sup_1" for st in d0["staff_options"])
    assert "13800002222" not in r0.get_data(as_text=True)

    # 2) 按员工目录 open_id + 姓名一键添加（不填手机号）
    r1 = client.post("/api/national-recipients", json={"name": "李督导", "open_id": "ou_sup_1", "note": "华中督导"})
    assert r1.status_code == 200
    item1 = r1.get_json()["item"]
    assert item1["name"] == "李督导" and item1["feishu_matched"] is True and item1["enabled"] is True
    assert "phone" not in item1

    # 3) 添加外部人员（姓名 + 手机号），响应中绝不回传手机号
    r2 = client.post("/api/national-recipients", json={"name": "刘明轩", "phone": "13988887777", "note": "总部"})
    assert r2.status_code == 200
    assert "13988887777" not in r2.get_data(as_text=True)
    item2 = r2.get_json()["item"]
    assert item2["name"] == "刘明轩" and item2["note"] == "总部"

    # 非法手机号/拿手机号当姓名均拒绝（400）
    assert client.post("/api/national-recipients", json={"name": "13988887777", "phone": "13988887777"}).status_code == 400
    assert client.post("/api/national-recipients", json={"name": "测试人", "phone": "12345"}).status_code == 400

    # 4) 编辑姓名与备注
    r_edit = client.post("/api/national-recipients", json={"id": item2["id"], "name": "刘明轩", "note": "全国统筹"})
    assert r_edit.status_code == 200
    assert r_edit.get_json()["item"]["note"] == "全国统筹"

    # 5) 停用与再启用
    r_off = client.post(f"/api/national-recipients/{item2['id']}/toggle", json={"enabled": False})
    assert r_off.status_code == 200 and r_off.get_json()["item"]["enabled"] is False
    r_on = client.post(f"/api/national-recipients/{item2['id']}/toggle", json={"enabled": True})
    assert r_on.status_code == 200 and r_on.get_json()["item"]["enabled"] is True

    # 6) /notifications 页面内嵌全国收件人管理栏，只显示姓名不显示手机号，JS 语法无误
    page = client.get("/notifications")
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert "全国收件人" in html and "管理全国收件人" in html
    assert "刘明轩" in html and "李督导" in html
    assert "13988887777" not in html and "13800002222" not in html and "138****" not in html
    assert "▼" not in html and "▾" not in html
    for script in re.findall(r"<script>(.*?)</script>", html, re.S):
        if "nr-manager-bar" in script:
            proc = subprocess.run(["node", "--check"], input=script, text=True, capture_output=True)
            assert proc.returncode == 0, proc.stderr

    # 7) RBAC 只读角色禁止增删改（403）且不返回 staff_options
    monkeypatch.setattr(stc_app, "_can_edit_cleaner_notify", lambda: False)
    r_ro = client.get("/api/national-recipients").get_json()
    assert r_ro["can_edit"] is False and r_ro["staff_options"] == []
    assert client.post("/api/national-recipients", json={"name": "越权", "phone": "13900009999"}).status_code == 403
    assert client.post(f"/api/national-recipients/{item2['id']}/toggle", json={"enabled": False}).status_code == 403
    assert client.delete(f"/api/national-recipients/{item2['id']}").status_code == 403

    # 8) 管理员删除成功
    monkeypatch.setattr(stc_app, "_can_edit_cleaner_notify", lambda: True)
    r_del = client.delete(f"/api/national-recipients/{item2['id']}")
    assert r_del.status_code == 200
    assert [it["name"] for it in r_del.get_json()["items"]] == ["李督导"]

    # 9) _actor() 对手机号登录名自动解析为真实姓名，绝不泄漏手机号
    with stc_app.app.test_request_context("/"):
        g.mhero_session = SimpleNamespace(display="", dn="", name="13800002222", role="admin")
        assert stc_app._actor() == "李督导"
    with stc_app.app.test_request_context("/"):
        g.mhero_session = SimpleNamespace(display="", dn="", name="13999998888", role="admin")
        assert stc_app._actor() == "管理员"


def test_weekly_report_and_alerts_deliver_to_national_recipients(tmp_path, monkeypatch):
    contacts_file = tmp_path / "store_directory.json"
    _write_contacts(contacts_file)
    nr_file = tmp_path / "national_recipients.json"
    nr_store = NationalRecipientStore(nr_file, contacts_path=contacts_file)
    nr_store.upsert({"name": "余飞", "open_id": "ou_yufei", "note": "启用"}, actor="刘明轩")
    disabled = nr_store.upsert({"name": "停用人员", "open_id": "ou_disabled"}, actor="刘明轩")
    nr_store.toggle(disabled["id"], enabled=False, actor="刘明轩")

    rules_file = tmp_path / "cleaner_rules.json"
    notify_store = NotifyConfigStore("cleaner", rules_file)
    notify_store.upsert_rule(
        {
            "id": "cleaner_weekly_report",
            "name": "客户群覆盖与超时统计周报推送",
            "enabled": True,
            "trigger_type": "weekly_coverage_report",
            "delivery_mode": "both",
            "msg_format": "card",
            "recipient_roles": ["group", "national"],
            "group_target": "oc_weekly_group",
            "title_template": "客户群覆盖周报（{周期起止}）",
            "body_template": "本周新增 {本周新增群数} 个群，未配机器人 {未配机器人群数} 个",
            "todo_summary_template": "复核客户群覆盖周报（{周期起止}）",
        },
        actor="刘明轩",
    )
    notify_store.upsert_rule(
        {
            "id": "cleaner_no_robot_alert",
            "name": "新增客户群未配置超时机器人督办",
            "enabled": True,
            "trigger_type": "new_group_no_robot",
            "trigger_params": {"threshold": 1},
            "delivery_mode": "notify",
            "msg_format": "card",
            "recipient_roles": ["store", "national"],
            "title_template": "待配提醒机器人 · {门店名称}",
            "body_template": "{门店名称}待配 {未配机器人群数} 个群",
            "todo_summary_template": "配置提醒机器人",
        },
        actor="刘明轩",
    )

    rows_file = tmp_path / "rows.json"
    rows_file.write_text(
        json.dumps(
            [
                {
                    "room_id": "wr_1",
                    "create_time": WEEK,
                    "store": "武汉光谷店",
                    "theater": "华中区",
                    "in_robot": 0,
                    "group_name": "武汉光谷新车群",
                }
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    metrics_file = tmp_path / "metrics.jsonl"
    metrics_file.write_text("", encoding="utf-8")

    monkeypatch.setenv("CLEANER_NOTIFY_RULES_FILE", str(rules_file))
    monkeypatch.setenv("CLEANER_NATIONAL_RECIPIENTS_FILE", str(nr_file))
    monkeypatch.setenv("MHERO_CONTACTS_EXPORT_PATH", str(contacts_file))
    monkeypatch.setenv("MHERO_HEROCLAW_URL", "http://127.0.0.1:9017")
    monkeypatch.setenv("MHERO_HEROCLAW_TOKEN", "test-hc-token")
    monkeypatch.setattr(wr, "send_chat_card", fc.send_chat_card)

    sent_payloads = []

    def fake_open(req, timeout=15):
        body = json.loads(req.data.decode("utf-8")) if req.data else {}
        if req.full_url.endswith("/api/v1/notify/send"):
            sent_payloads.append(body)
            return io.BytesIO(
                json.dumps({"ok": True, "notify_ok": True, "todo_ok": True, "external_id": f"hc-{len(sent_payloads)}"}).encode()
            )
        return io.BytesIO(json.dumps({"ok": True}).encode())

    monkeypatch.setattr("urllib.request.urlopen", fake_open)
    res = wr.run_weekly_report(
        WEEK,
        dry_run=False,
        chat_store_json=rows_file,
        metrics_jsonl=metrics_file,
        state_path=tmp_path / "state.json",
        out_dir=tmp_path / "out",
        contacts_path=contacts_file,
        national_path=nr_file,
    )
    assert not res["skipped"]
    # 停用全国收件人绝不发送
    assert not any(p.get("open_id") == "ou_disabled" for p in sent_payloads)
    # 启用全国收件人「余飞」同时收到周报（both）与新增群未配机器人告警（notify），且带真实姓名
    weekly_national = [
        p for p in sent_payloads if p.get("rule_id") == "cleaner_weekly_report" and p.get("open_id") == "ou_yufei"
    ]
    assert len(weekly_national) == 1
    assert weekly_national[0]["recipient_name"] == "余飞"
    assert weekly_national[0]["recipient_role"] == "national"
    assert weekly_national[0]["channel"] == "both"

    alert_targets = {
        (p.get("open_id"), p.get("recipient_name"), p.get("recipient_role"))
        for p in sent_payloads
        if p.get("rule_id") == "cleaner_no_robot_alert"
    }
    assert ("ou_yufei", "余飞", "national") in alert_targets
    assert ("ou_mgr_1", "张店长", "store") in alert_targets
