import copy
import json
import sqlite3
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from flask import Flask, g
from openpyxl import load_workbook

import weekly_report as wr
import weekly_report_state as state
from weekly_report_web import register_weekly_reports

WEEK = "2026-10-19"


def group(at, **extra):
    return {"room_id": at, "create_time": at, "store": "甲店", "theater": "华东", "in_robot": 1, **extra}


def test_week_and_time_boundaries():
    rows = [group(at) for at in [
        "2026-10-18T23:59:59+08:00", "2026-10-18T16:00:00Z",
        "2026-10-25T23:59:59.999999+08:00", "2026-10-26T00:00:00+08:00", "bad", "",
    ]]
    before = copy.deepcopy(rows)
    report = wr.build_weekly_report(WEEK, rows, [])
    assert len(report["new_groups"]) == 2
    assert report["new_robot_groups"] == 2
    assert report["invalid_create_times"] == 2
    assert rows == before
    assert wr.parse_time("2026-10-19 00:00:00").utcoffset() == timedelta(hours=8)
    assert wr.previous_week_start(datetime(2026, 10, 26).date()).isoformat() == WEEK
    with pytest.raises(ValueError):
        wr.week_bounds("2026-10-20")


def test_theaters_and_metrics():
    rows = [group(WEEK), group(WEEK, in_robot="0", store="乙店"), group(WEEK, theater="", store="", in_robot=0)]
    metrics = [
        {"tier": "groups", "start": "2026-10-25T12:00:00+08:00", "status": "failed", "counts": {"groups": 12, "new_groups": 3, "robot_rooms_added": 7, "groups_updated": 8}},
        {"tier": "groups", "start": WEEK, "status": "success", "counts": {"groups": 10, "new_groups": 2, "updated_groups": 4, "groups_updated": 4, "renamed_groups": 2, "in_robot_updated": 1}},
        {"tier": "members", "start": WEEK, "status": "failed", "counts": {"new_groups": 999}},
        {"tier": "groups", "start": "2026-10-26", "status": "failed"},
    ]
    before = copy.deepcopy(metrics)
    report = wr.build_weekly_report(WEEK, rows, metrics)
    assert report["coverage"] == {"groups": 3, "robot_groups": 1, "coverage_rate": 1/3, "stores": 2, "robot_stores": 1}
    assert report["theaters"][0]["new_groups"] == 2
    assert report["sync"]["new_groups"] == 5
    assert report["sync"]["updated_groups"] == 12
    assert report["sync"]["failures"] == 1
    assert report["sync"]["opening_counts"]["groups"] == 10
    assert report["sync"]["closing_counts"]["groups"] == 12
    assert metrics == before


def test_timeout_and_excel(tmp_path):
    # 10 分钟不计入主数字；仅 chat_time_out/minutes >= 30
    events = [
        {"created_at": WEEK, "theater": "华东", "exclude_reason": "", "chat_time_out": 30},
        {"created_at": WEEK, "theater": "华东", "exclude_reason": None, "minutes": 30},
        {"created_at": WEEK, "theater": "华东", "exclude_reason": "剔除", "chat_time_out": 30},
        {"created_at": WEEK, "theater": "华东", "exclude_reason": "", "chat_time_out": 10},
        {"created_at": WEEK, "theater": "华东", "exclude_reason": "", "rule_name": "10 分钟未回复预警"},
        {"created_at": "2026-10-26", "exclude_reason": "", "chat_time_out": 30},
    ]
    report = wr.build_weekly_report(WEEK, [group(WEEK, group_name="=1+1")], [], events)
    assert report["timeout"]["events"] == 3
    assert report["timeout"]["valid"] == 2
    assert report["timeout"]["min_minutes"] == 30
    assert report["new_no_robot_groups"] == 0
    summary = {"events": 3, "valid": 2, "min_minutes": 30, "by_theater": [["华东", 3]], "valid_by_theater": [["华东", 2]]}
    built = wr.build_weekly_report(WEEK, [], [], timeout_summary=summary)["timeout"]
    assert built["events"] == report["timeout"]["events"] and built["valid"] == report["timeout"]["valid"]
    summary["events"] = 4
    with pytest.raises(ValueError):
        wr.build_weekly_report(WEEK, [], [], timeout_summary=summary)
    with pytest.raises(ValueError):
        wr.build_weekly_report(WEEK, [], [], timeout_summary={**summary, "events": 3, "min_minutes": 10})
    path = wr.write_weekly_excel(report, tmp_path / "test.xlsx")
    book = load_workbook(path)
    try:
        assert book.sheetnames[:4] == ["本周新建群", "售后区域覆盖", "同步运行", "超时事件"]
        assert book["本周新建群"]["B2"].data_type == "s"
        assert book["本周新建群"]["B2"].value == "=1+1"
        assert "≥30分钟触发" in [c.value for c in book["超时事件"][1]]
    finally:
        book.close()
    brief = wr.render_brief(report, "/weekly-reports/test.xlsx")
    assert "本周新建客户群 1 个" in brief and "已拉机器人 1" in brief and "未拉 0" in brief
    assert "超时有效触发 2 条" in brief
    assert "规则剔除后有效" not in brief
    assert "chat_time_out" not in brief
    assert "明细下载" not in brief
    # 简报售后区域逐行（不含大客户/未归属）；有效为 0 的区域超时行省略
    for name in wr.BRIEF_THEATERS:
        assert f"{name}：新建" in brief
    assert "大客户大区" not in brief and "未归属区域" not in brief and "未归属战区" not in brief
    assert "华东区：新建1（已拉1/未拉0）。" in brief
    assert "华东区：有效2。" in brief
    assert "触发" not in brief or "有效触发" in brief
    assert "华中区：新建0（已拉0/未拉0）。" in brief
    assert "华中区：有效" not in brief  # 0 有效省略
    card = wr.build_weekly_card(brief, "https://store-timeout-cleaner.41box.com/weekly-reports/test.xlsx")
    actions = card["elements"][1]["actions"]
    assert [a["text"]["content"] for a in actions] == ["查看超时统计", "前往企业微信管理", "下载明细"]
    assert actions[0]["type"] == "primary" and actions[0]["url"] == "https://sso-after-sales.m-hero.com/timeout/timeout"
    assert actions[1]["type"] == "default" and actions[1]["url"] == "https://sso-after-sales.m-hero.com/timeout/"
    assert actions[2]["url"].endswith("test.xlsx")
    assert "未提供数据" in wr.render_brief(wr.build_weekly_report(WEEK, [], []))


@pytest.fixture
def inputs(tmp_path, monkeypatch):
    rows = tmp_path / "rows.json"
    rows.write_text(json.dumps([group(WEEK)]))
    metrics = tmp_path / "metrics.jsonl"
    metrics.write_text("")
    monkeypatch.setattr(wr, "send_chat_card", lambda *args: pytest.fail("dry-run 不得发送"))
    return dict(chat_store_json=rows, metrics_jsonl=metrics, state_path=tmp_path / "state.json", out_dir=tmp_path / "out")


def test_dry_run_then_send_and_dedupe(inputs, monkeypatch):
    result = wr.run_weekly_report(WEEK, dry_run=True, **inputs)
    assert result["dry_run"] and (inputs["out_dir"] / "brief.txt").is_file()
    assert state.load_state(inputs["state_path"])[WEEK]["status"] == "dry_run"
    calls = []
    monkeypatch.setattr(wr, "send_chat_card", lambda *args: calls.append(args) or {"message_id": "mock"})
    wr.run_weekly_report(WEEK, dry_run=False, **inputs)
    assert len(calls) == 1
    assert wr.run_weekly_report(WEEK, dry_run=False, **inputs)["skip_reason"] == "sent"
    wr.run_weekly_report(WEEK, dry_run=True, **inputs)
    assert state.load_state(inputs["state_path"])[WEEK]["status"] == "sent"
    wr.run_weekly_report(WEEK, dry_run=False, force=True, **inputs)
    assert len(calls) == 2


@pytest.mark.parametrize("at,blocked", [("bad", True), ("2099-01-01", True), (None, True), ("2020-01-01", False)])
def test_sending_timeout(inputs, monkeypatch, at, blocked):
    previous = {"status": "sending", "at": at}
    state.save_state(inputs["state_path"], {WEEK: previous})
    monkeypatch.setattr(wr, "send_chat_card", lambda *args: {})
    result = wr.run_weekly_report(WEEK, dry_run=False, **inputs)
    assert result["skipped"] == blocked
    if blocked:
        assert result["skip_reason"] == "sending"
        wr.run_weekly_report(WEEK, dry_run=True, **inputs)
        assert state.load_state(inputs["state_path"])[WEEK] == previous


def test_sending_current_and_send_failure(inputs, monkeypatch):
    previous = {"status": "sending", "at": datetime.now(wr.SHANGHAI).isoformat()}
    state.save_state(inputs["state_path"], {WEEK: previous})
    assert wr.run_weekly_report(WEEK, dry_run=False, **inputs)["skip_reason"] == "sending"

    def fail(*args):
        raise RuntimeError("mock failure")

    monkeypatch.setattr(wr, "send_chat_card", fail)
    with pytest.raises(RuntimeError):
        wr.run_weekly_report(WEEK, dry_run=False, force=True, **inputs)
    assert state.load_state(inputs["state_path"])[WEEK] == previous
    state.save_state(inputs["state_path"], {})
    with pytest.raises(RuntimeError):
        wr.run_weekly_report(WEEK, dry_run=False, **inputs)
    assert state.load_state(inputs["state_path"])[WEEK]["status"] == "failed"


def test_lock_force_and_corruption(inputs):
    with state.report_lock(inputs["state_path"]) as acquired:
        assert acquired
        assert wr.run_weekly_report(WEEK, dry_run=True, force=True, **inputs)["skip_reason"] == "locked"
    inputs["state_path"].write_text('{"week": {"status": "broken"}}')
    with pytest.raises(ValueError):
        wr.run_weekly_report(WEEK, dry_run=True, force=True, **inputs)
    inputs["state_path"].write_text("broken")
    with pytest.raises(ValueError):
        state.load_state(inputs["state_path"])


def test_atomic_write_failure(tmp_path, monkeypatch):
    path = tmp_path / "state.json"
    state.save_state(path, {WEEK: {"status": "sent"}})
    before = path.read_bytes()

    def fail(*args):
        raise OSError("mock replace failure")

    monkeypatch.setattr(state.os, "replace", fail)
    with pytest.raises(OSError):
        state.save_state(path, {})
    assert path.read_bytes() == before
    assert not list(tmp_path.glob("*.tmp"))


def test_sent_write_failure_preserves_sending(inputs, monkeypatch):
    real_save = wr.save_state

    def save(path, data):
        if data[WEEK]["status"] == "sent":
            raise OSError("mock disk failure")
        real_save(path, data)

    monkeypatch.setattr(wr, "save_state", save)
    monkeypatch.setattr(wr, "send_chat_card", lambda *args: {})
    with pytest.raises(OSError):
        wr.run_weekly_report(WEEK, dry_run=False, **inputs)
    assert state.load_state(inputs["state_path"])[WEEK]["status"] == "sending"


@pytest.mark.parametrize("hour,minute", [(0, 0), (23, 55), (8, 35), (9, 5), (9, 25), (9, 35), (12, 4), (24, 0)])
def test_invalid_schedule(tmp_path, hour, minute):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"hour": hour, "minute": minute}))
    with pytest.raises(ValueError):
        wr.load_config(path)


def test_cli_and_scheduled_disabled():
    with pytest.raises(SystemExit) as exc:
        wr.main(["--send", "--dry-run"])
    assert exc.value.code == 2
    assert wr.main(["--scheduled"]) == 0


def test_db_readonly_and_snapshot_isolation(tmp_path, inputs):
    path = tmp_path / "data.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE chat_store (create_time TEXT, in_robot INTEGER)")
        conn.execute("INSERT INTO chat_store VALUES (?, 1)", (WEEK,))
        conn.execute("CREATE TABLE timeout_event (created_at TEXT, theater TEXT, exclude_reason TEXT, rule_id TEXT)")
        conn.execute("CREATE TABLE timeout_rule (rule_id TEXT PRIMARY KEY, rule_name TEXT, chat_time_out INTEGER)")
        conn.execute("INSERT INTO timeout_rule VALUES ('r30', '30 分钟未回复预警', 30)")
        conn.execute("INSERT INTO timeout_rule VALUES ('r10', '10 分钟未回复预警', 10)")
        conn.execute("INSERT INTO timeout_event VALUES (?, '华东', '', 'r30')", (WEEK,))
        conn.execute("INSERT INTO timeout_event VALUES (?, '华东', '', 'r10')", (WEEK,))
    before = path.read_bytes()
    args = {**inputs, "chat_store_json": None, "db_path": path}
    result = wr.run_weekly_report(WEEK, dry_run=True, **args)
    assert result["report"]["timeout"]["events"] == 1
    assert result["report"]["timeout"]["valid"] == 1
    assert path.read_bytes() == before
    result = wr.run_weekly_report(WEEK, dry_run=True, **inputs)
    assert result["report"]["timeout"] is None


def test_routes_require_session_and_prevent_traversal(tmp_path):
    app = Flask(__name__, template_folder=str(wr.ROOT / "templates"))
    app.config["WEEKLY_REPORT_DIR"] = str(tmp_path)
    register_weekly_reports(app)
    session_role = None

    @app.before_request
    def login():
        if session_role is not None:
            g.mhero_session = SimpleNamespace(role=session_role)

    client = app.test_client()
    assert client.get("/weekly-reports").status_code == 401
    assert client.get(f"/weekly-reports/{WEEK}_weekly.xlsx").status_code == 401

    filename = f"{WEEK}_weekly.xlsx"
    (tmp_path / filename).write_bytes(b"test")

    # store / user 不可访问全量周报（403）
    for blocked_role in ("store", "user"):
        session_role = blocked_role
        assert client.get("/weekly-reports").status_code == 403
        assert client.get("/weekly-reports/" + filename).status_code == 403

    session_role = "supervisor"
    assert client.get("/weekly-reports").status_code == 200
    response = client.get("/weekly-reports/" + filename)
    assert response.data == b"test" and response.headers["Cache-Control"] == "private, no-store"
    for name in ("../state.json", "%2e%2e/state.json", "state.json", "sub/" + filename):
        assert client.get("/weekly-reports/" + name).status_code == 404
    (tmp_path / filename).unlink()
    (tmp_path / filename).symlink_to(tmp_path.parent / "outside.xlsx")
    assert client.get("/weekly-reports/" + filename).status_code == 404


def test_real_app_route_registration():
    from app import app
    assert {"weekly_reports", "weekly_report_download"} <= {rule.endpoint for rule in app.url_map.iter_rules()}


def test_generation_failure_and_protected_state(inputs):
    inputs["metrics_jsonl"].write_text("bad json\n")
    with pytest.raises(ValueError):
        wr.run_weekly_report(WEEK, dry_run=True, **inputs)
    assert state.load_state(inputs["state_path"])[WEEK]["status"] == "failed"
    previous = {"status": "sent", "at": WEEK}
    state.save_state(inputs["state_path"], {WEEK: previous})
    with pytest.raises(ValueError):
        wr.run_weekly_report(WEEK, dry_run=True, **inputs)
    assert state.load_state(inputs["state_path"])[WEEK] == previous


def test_lock_across_processes(tmp_path):
    import subprocess
    import sys

    path = tmp_path / "state.json"
    with state.report_lock(path):
        child = subprocess.run([
            sys.executable, "-c",
            "from weekly_report_state import report_lock; import sys; "
            "\nwith report_lock(sys.argv[1]) as acquired: print(acquired)", str(path),
        ], cwd=wr.ROOT, check=True, capture_output=True, text=True)
        assert child.stdout.strip() == "False"
    with state.report_lock(path) as acquired:
        assert acquired


def test_feishu_client_uses_mocked_transport(monkeypatch):
    import io
    import urllib.error
    import feishu_client as fc

    monkeypatch.setenv("FEISHU_APP_ID", "test-app")
    monkeypatch.setenv("FEISHU_APP_SECRET", "test-secret")
    calls = []

    def fake_open(request, timeout):
        calls.append(request)
        payload = ({"code": 0, "tenant_access_token": "mock-token"} if len(calls) % 2 == 1
                   else {"code": 0, "data": {"message_id": "mock-id"}})
        return io.BytesIO(json.dumps(payload).encode())

    monkeypatch.setattr(fc.urllib.request, "urlopen", fake_open)
    assert fc.send_chat_text("mock-chat", "测试") == {"message_id": "mock-id"}
    assert json.loads(json.loads(calls[1].data)["content"])["text"] == "测试"
    card = {"config": {"wide_screen_mode": True}, "elements": []}
    assert fc.send_chat_card("mock-chat", card) == {"message_id": "mock-id"}
    body = json.loads(calls[3].data)
    assert body["msg_type"] == "interactive"
    assert json.loads(body["content"]) == card
    assert calls[3].get_header("Authorization") == "Bearer mock-token"

    def fail(*args, **kwargs):
        raise urllib.error.URLError("test-secret mock-token")

    monkeypatch.setattr(fc.urllib.request, "urlopen", fail)
    with pytest.raises(RuntimeError) as exc:
        fc.send_chat_card("mock-chat", card)
    assert "test-secret" not in str(exc.value) and "mock-token" not in str(exc.value)
    with pytest.raises(ValueError):
        fc.send_chat_card("", card)
    with pytest.raises(ValueError):
        fc.send_chat_card("mock-chat", "not-a-card")


def test_cleaner_heroclaw_routing_and_notifications_page(tmp_path, monkeypatch, inputs):
    import io
    import app as stc_app
    import feishu_client as fc

    rules_file = tmp_path / "cleaner_rules.json"
    monkeypatch.setenv("CLEANER_NOTIFY_RULES_FILE", str(rules_file))
    if stc_app._cleaner_notify_store is not None:
        monkeypatch.setattr(stc_app._cleaner_notify_store, "path", rules_file)

    client = stc_app.app.test_client()
    r = client.get("/notifications")
    assert r.status_code == 200
    html = r.get_data(as_text=True)
    assert "通知管理" in html
    assert "客户群覆盖与超时统计周报推送" in html
    assert "▼" not in html and "▾" not in html

    r_save = client.post(
        "/api/notifications/rules",
        json={
            "id": "cleaner_weekly_report",
            "name": "客户群覆盖与超时统计周报推送",
            "enabled": True,
            "trigger_type": "weekly_coverage_report",
            "delivery_mode": "both",
            "msg_format": "card",
            "recipient_roles": ["group", "national"],
            "custom_recipients": ["13800138000"],
            "group_target": "oc_override_chat",
            "title_template": "客户群周报（{周期起止}）",
            "body_template": "新增群：{本周新增群数}",
            "todo_summary_template": "复核客户群覆盖周报（{周期起止}）",
        },
    )
    assert r_save.status_code == 200

    # 启用 MHERO_HEROCLAW_URL 后，群消息与飞书待办均统一走 HeroClaw 接口
    monkeypatch.setattr(wr, "send_chat_card", fc.send_chat_card)
    monkeypatch.setenv("MHERO_HEROCLAW_URL", "http://127.0.0.1:9017")
    monkeypatch.setenv("MHERO_HEROCLAW_TOKEN", "test-hc-token")
    sent_payloads = []

    def fake_hc_open(req, timeout=15):
        url = req.full_url
        body = json.loads(req.data.decode("utf-8")) if req.data else {}
        if url.endswith("/api/v1/notify/send"):
            sent_payloads.append(body)
            return io.BytesIO(json.dumps({"ok": True, "notify_ok": True, "todo_ok": True, "external_id": f"hc-{len(sent_payloads)}"}).encode())
        return io.BytesIO(json.dumps({"ok": True}).encode())

    monkeypatch.setattr("urllib.request.urlopen", fake_hc_open)
    res = wr.run_weekly_report(WEEK, dry_run=False, **inputs)
    assert not res["skipped"]
    targets = [(p["channel"], p["sub_type"], p.get("chat_id") or p.get("phone")) for p in sent_payloads]
    assert ("notify", "chat_card", "oc_override_chat") in targets
    assert ("both", "interactive", "13800138000") in targets

    # 停用规则时自动跳过发送（除非 force=True）
    client.post("/api/notifications/rules/cleaner_weekly_report/toggle", json={"enabled": False})
    res_skip = wr.run_weekly_report("2026-10-12", dry_run=False, **inputs)
    assert res_skip["skipped"] and res_skip["skip_reason"] == "rule_disabled"

    # 验证卡片标题已套用通知管理模板
    card_payloads = [p for p in sent_payloads if p.get("sub_type") == "chat_card"]
    assert card_payloads and "客户群周报（2026-10-19 ~ 2026-10-25）" in card_payloads[0].get("title", "")


def test_cleaner_notify_rbac_and_delivery_modes(tmp_path, monkeypatch, inputs):
    import io
    import app as stc_app
    import feishu_client as fc

    rules_file = tmp_path / "cleaner_rules_rbac.json"
    monkeypatch.setenv("CLEANER_NOTIFY_RULES_FILE", str(rules_file))
    if stc_app._cleaner_notify_store is not None:
        monkeypatch.setattr(stc_app._cleaner_notify_store, "path", rules_file)

    # RBAC：只读管理员 / 督导 / 普通用户均不可修改或测试发送通知规则（403）
    for role in ("readonly_admin", "supervisor", "user"):
        with stc_app.app.test_request_context("/api/notifications/config"):
            g.mhero_session = SimpleNamespace(role=role, ga=False, display=f"测试{role}", name=role)
            assert stc_app._can_edit_cleaner_notify() is False
            assert stc_app._actor() == f"测试{role}"
    with stc_app.app.test_request_context("/api/notifications/config"):
        g.mhero_session = SimpleNamespace(role="admin", ga=False, display="系统管理员", name="admin")
        assert stc_app._can_edit_cleaner_notify() is True
        assert stc_app._actor() == "系统管理员"

    # 通过 monkeypatch 模拟只读态请求写接口返回 403
    monkeypatch.setattr(stc_app, "_can_edit_cleaner_notify", lambda: False)
    client = stc_app.app.test_client()
    cfg_resp = client.get("/api/notifications/config").get_json()
    assert cfg_resp["ok"] is True and cfg_resp["can_edit"] is False
    assert client.post("/api/notifications/rules", json={"name": "越权规则"}).status_code == 403
    assert client.post("/api/notifications/rules/cleaner_weekly_report/toggle", json={"enabled": False}).status_code == 403
    assert client.post("/api/notifications/rules/cleaner_weekly_report/delete").status_code == 403
    assert client.post("/api/notifications/test", json={"rule_id": "cleaner_weekly_report", "dry_run": True}).status_code == 403

    # 恢复可编辑态：校验非法模板占位符拦截、测试发送强校验手机号防群发、操作审计与中心配置同步
    monkeypatch.setattr(stc_app, "_can_edit_cleaner_notify", lambda: True)
    bad_tpl = client.post(
        "/api/notifications/rules",
        json={
            "id": "cleaner_weekly_report",
            "name": "客户群覆盖与超时统计周报推送",
            "enabled": True,
            "trigger_type": "weekly_coverage_report",
            "delivery_mode": "notify",
            "msg_format": "card",
            "recipient_roles": ["group"],
            "title_template": "非法模板 {不存在的变量}",
            "body_template": "正常内容",
            "todo_summary_template": "查阅周报",
        },
    )
    assert bad_tpl.status_code == 400
    bad_test = client.post(
        "/api/notifications/test",
        json={"rule_id": "cleaner_weekly_report", "dry_run": False, "test_phone": ""},
    )
    assert bad_test.status_code == 400

    monkeypatch.setattr(wr, "send_chat_card", fc.send_chat_card)
    monkeypatch.setattr(wr, "send_chat_text", fc.send_chat_text)
    monkeypatch.setenv("MHERO_HEROCLAW_URL", "http://127.0.0.1:9017")
    monkeypatch.setenv("MHERO_HEROCLAW_TOKEN", "test-hc-token")

    sent_payloads = []
    synced_urls = []

    def fake_hc_open(req, timeout=15):
        url = req.full_url
        body = json.loads(req.data.decode("utf-8")) if req.data else {}
        if url.endswith("/api/v1/notify/send"):
            sent_payloads.append(body)
            return io.BytesIO(json.dumps({"ok": True, "notify_ok": True, "todo_ok": True, "external_id": f"hc-{len(sent_payloads)}"}).encode())
        if "/api/v1/configs/cleaner" in url:
            synced_urls.append(url)
        return io.BytesIO(json.dumps({"ok": True}).encode())

    monkeypatch.setattr("urllib.request.urlopen", fake_hc_open)

    # 1) msg_format=text 发送纯文本群消息，且保存自动同步 /api/v1/configs/cleaner 并写操作留痕
    assert client.post(
        "/api/notifications/rules",
        json={
            "id": "cleaner_weekly_report",
            "name": "客户群覆盖与超时统计周报推送",
            "enabled": True,
            "trigger_type": "weekly_coverage_report",
            "trigger_params": {"trigger_time": "周二 10:15"},
            "delivery_mode": "notify",
            "msg_format": "text",
            "recipient_roles": ["group"],
            "group_target": "oc_text_chat",
            "title_template": "文本周报（{周期起止}）",
            "body_template": "覆盖率：{覆盖率}",
            "todo_summary_template": "查阅周报",
        },
    ).status_code == 200
    assert any(u.endswith("/api/v1/configs/cleaner") for u in synced_urls)
    assert stc_app._cleaner_notify_store.list_audit()
    notif_html = client.get("/notifications").get_data(as_text=True)
    assert "规则变更操作记录" in notif_html
    assert "▼" not in notif_html and "▾" not in notif_html
    assert wr._parse_weekly_trigger_time("周二 10:15") == (1, 10, 15)
    assert wr._should_run_scheduled(wr.load_config(), datetime(2026, 10, 20, 10, 15, tzinfo=wr.SHANGHAI)) is True
    assert wr._should_run_scheduled(wr.load_config(), datetime(2026, 10, 19, 9, 40, tzinfo=wr.SHANGHAI)) is False

    res_txt = wr.run_weekly_report(WEEK, dry_run=False, **inputs)
    assert not res_txt["skipped"]
    assert any(p["sub_type"] == "chat_text" and p.get("chat_id") == "oc_text_chat" for p in sent_payloads)

    # 2) delivery_mode=todo 仅创建个人飞书待办，不推群消息
    sent_payloads.clear()
    assert client.post(
        "/api/notifications/rules",
        json={
            "id": "cleaner_weekly_report",
            "name": "客户群覆盖与超时统计周报推送",
            "enabled": True,
            "trigger_type": "weekly_coverage_report",
            "delivery_mode": "todo",
            "msg_format": "card",
            "recipient_roles": ["national"],
            "custom_recipients": ["13900139000"],
            "group_target": "oc_should_not_send",
            "title_template": "周报待办（{周期起止}）",
            "body_template": "新增群：{本周新增群数}",
            "todo_summary_template": "复核覆盖周报（{周期起止}）",
        },
    ).status_code == 200
    res_todo = wr.run_weekly_report("2026-10-12", dry_run=False, **inputs)
    assert not res_todo["skipped"]
    assert not any(p.get("chat_id") == "oc_should_not_send" for p in sent_payloads)
    assert any(p["channel"] == "todo" and p.get("phone") == "13900139000" for p in sent_payloads)


def test_cleaner_store_alert_rules_dispatch_via_heroclaw(tmp_path, monkeypatch):
    import io
    from mhero_auth.heroclaw import NotifyConfigStore

    rules_file = tmp_path / "alert_rules.json"
    store = NotifyConfigStore("cleaner", rules_file)
    # 启用内置新增未配机器人规则，并新增一条门店超时阈值规则
    store.upsert_rule(
        {
            "id": "cleaner_timeout_alert",
            "name": "门店超时频发督办",
            "enabled": True,
            "trigger_type": "store_timeout_threshold",
            "trigger_params": {"threshold": 2},
            "delivery_mode": "both",
            "msg_format": "card",
            "recipient_roles": ["store", "supervisor"],
            "title_template": "门店超时督办 · {门店名称}",
            "body_template": "{门店名称}（{区域}）本周有效超时 {有效超时次数} 次",
            "todo_summary_template": "跟进门店超时：{门店名称}（{有效超时次数}次）",
        },
        actor="测试管理员",
    )

    contacts_file = tmp_path / "store_directory.json"
    contacts_file.write_text(
        json.dumps(
            {
                "stores": [
                    {
                        "code": "S001",
                        "name": "甲店",
                        "region": "华东区",
                        "status": "active",
                        "service_managers": [{"name": "张店长", "phone": "13800001111", "open_id": "ou_mgr_1"}],
                        "supervisor": {"name": "李督导", "phone": "13800002222", "open_id": "ou_sup_1"},
                    }
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    report = wr.build_weekly_report(
        WEEK,
        [group(WEEK, store="甲店", theater="华东区", in_robot=0, group_name="甲店新车主群")],
        [],
        timeout_events=[
            {"created_at": WEEK, "store": "甲店", "theater": "华东区", "exclude_reason": "", "minutes": 30},
            {"created_at": WEEK, "store": "甲店", "theater": "华东区", "exclude_reason": "", "minutes": 30},
        ],
    )
    assert report["timeout"]["by_store"] == [{"store": "甲店", "theater": "华东区", "events": 2, "valid": 2}]

    monkeypatch.setenv("MHERO_HEROCLAW_URL", "http://127.0.0.1:9017")
    monkeypatch.setenv("MHERO_HEROCLAW_TOKEN", "test-hc-token")
    sent_payloads = []

    def fake_hc_open(req, timeout=15):
        body = json.loads(req.data.decode("utf-8")) if req.data else {}
        if req.full_url.endswith("/api/v1/notify/send"):
            sent_payloads.append(body)
            return io.BytesIO(json.dumps({"ok": True, "notify_ok": True, "todo_ok": True, "external_id": f"hc-{len(sent_payloads)}"}).encode())
        return io.BytesIO(json.dumps({"ok": True}).encode())

    monkeypatch.setattr("urllib.request.urlopen", fake_hc_open)
    res = wr.dispatch_alert_rules(report, notify_store=store, contacts_path=contacts_file)
    assert res == {"no_robot_dispatched": 1, "timeout_dispatched": 1}
    sent_pairs = {(p["rule_id"], p["open_id"], p["channel"]) for p in sent_payloads}
    assert ("cleaner_no_robot_alert", "ou_mgr_1", "both") in sent_pairs
    assert ("cleaner_no_robot_alert", "ou_sup_1", "both") in sent_pairs
    assert ("cleaner_timeout_alert", "ou_mgr_1", "both") in sent_pairs
    assert ("cleaner_timeout_alert", "ou_sup_1", "both") in sent_pairs

    # 校验所有单店告警卡片与飞书待办均携带结构化 buttons：[查看本店详情](primary) + [查看超时统计](default)
    expected_store_url = "https://sso-after-sales.m-hero.com/timeout/stores/S001"
    expected_timeout_url = "https://sso-after-sales.m-hero.com/timeout/timeout"
    no_robot_payloads = [p for p in sent_payloads if p["rule_id"] == "cleaner_no_robot_alert"]
    assert no_robot_payloads
    for p in no_robot_payloads:
        assert p["action_label"] == "查看本店详情"
        assert p["action_url"] == expected_store_url
        assert p["buttons"] == [
            {"label": "查看本店详情", "url": expected_store_url, "type": "primary"},
            {"label": "查看超时统计", "url": expected_timeout_url, "type": "default"},
        ]
        card_actions = [a for el in (p.get("card") or {}).get("elements", []) if el.get("tag") == "action" for a in el.get("actions", [])]
        assert [(a["text"]["content"], a["type"], a["url"]) for a in card_actions] == [
            ("查看本店详情", "primary", expected_store_url),
            ("查看超时统计", "default", expected_timeout_url),
        ]
        todo = p.get("todo") or {}
        assert todo["origin_url"] == expected_store_url
        assert todo["origin_title"] == "查看本店详情"
        assert expected_store_url in todo["description"]

    timeout_payloads = [p for p in sent_payloads if p["rule_id"] == "cleaner_timeout_alert"]
    assert timeout_payloads
    for p in timeout_payloads:
        assert p["action_label"] == "查看本店详情"
        assert p["action_url"] == expected_store_url
        assert p["buttons"] == [
            {"label": "查看本店详情", "url": expected_store_url, "type": "primary"},
            {"label": "查看超时统计", "url": expected_timeout_url, "type": "default"},
        ]
        card_actions = [a for el in (p.get("card") or {}).get("elements", []) if el.get("tag") == "action" for a in el.get("actions", [])]
        assert [(a["text"]["content"], a["type"], a["url"]) for a in card_actions] == [
            ("查看本店详情", "primary", expected_store_url),
            ("查看超时统计", "default", expected_timeout_url),
        ]
        todo = p.get("todo") or {}
        assert todo["origin_url"] == expected_store_url
        assert todo["origin_title"] == "查看本店详情"
        assert expected_store_url in todo["description"]


def test_cleaner_action_links_and_zero_group_assign_rules(tmp_path, monkeypatch, inputs):
    import io
    import app as stc_app
    import feishu_client as fc
    from mhero_auth.heroclaw import NotifyConfigStore

    # 1) 绝不包含任何「指派未归属门店客户群 / 客户群归属」通知或待办规则
    rules_file = tmp_path / "cleaner_links_rules.json"
    store = NotifyConfigStore("cleaner", rules_file)
    spec = store.spec()
    for trig in spec.get("triggers") or []:
        t_key = str(trig.get("key") or "")
        t_lbl = str(trig.get("label") or "")
        assert "pending_group" not in t_key and "unassigned_group" not in t_key
        assert "未归属门店客户群" not in t_lbl and "指派未归属" not in t_lbl
    for r in store.list_rules():
        assert not wr._is_group_assign_rule(r)
        assert "未归属门店客户群" not in str(r.get("name") or "")
        assert "指派未归属" not in str(r.get("name") or "")

    assert wr._is_group_assign_rule({"id": "pending_groups", "name": "指派未归属门店客户群"}) is True
    assert wr._is_group_assign_rule({"id": "custom_x", "name": "待指派客户群提醒"}) is True

    # 2) 公网深链接构造（默认走 sso-after-sales.m-hero.com，忽略遗留 41box 域名，支持 MHERO_PUBLIC_BASE_URL）
    monkeypatch.delenv("MHERO_PUBLIC_BASE_URL", raising=False)
    monkeypatch.setenv("STC_LINK_BASE", "https://store-timeout-cleaner.41box.com")
    assert wr._resolve_weekly_download_url("https://store-timeout-cleaner.41box.com", f"{WEEK}_weekly.xlsx") == (
        f"https://sso-after-sales.m-hero.com/timeout/weekly-reports/{WEEK}_weekly.xlsx"
    )
    assert wr.build_weekly_reports_url() == "https://sso-after-sales.m-hero.com/timeout/weekly-reports"
    assert wr.build_timeout_stats_url() == "https://sso-after-sales.m-hero.com/timeout/timeout"
    assert wr.build_coverage_home_url() == "https://sso-after-sales.m-hero.com/timeout/"
    # 未归属区域不拼接无意义 theater 参数
    assert "theater=" not in wr.build_timeout_stats_url(theater="未归属区域", store="测试门店")
    assert "q=" in wr.build_timeout_stats_url(theater="未归属区域", store="测试门店")

    card = wr.build_weekly_card("周报摘要", f"https://sso-after-sales.m-hero.com/timeout/weekly-reports/{WEEK}_weekly.xlsx")
    actions = card["elements"][1]["actions"]
    assert [(a["text"]["content"], a["type"], a["url"]) for a in actions] == [
        ("查看超时统计", "primary", "https://sso-after-sales.m-hero.com/timeout/timeout"),
        ("前往企业微信管理", "default", "https://sso-after-sales.m-hero.com/timeout/"),
        ("下载明细", "default", f"https://sso-after-sales.m-hero.com/timeout/weekly-reports/{WEEK}_weekly.xlsx"),
    ]
    assert card["elements"][2]["elements"][0]["content"] == "猛士售后智能管理 · HeroClaw"

    # 3) 周报群卡片、群文本与个人待办均携带精准 action_url / action_label
    monkeypatch.setenv("CLEANER_NOTIFY_RULES_FILE", str(rules_file))
    if stc_app._cleaner_notify_store is not None:
        monkeypatch.setattr(stc_app._cleaner_notify_store, "path", rules_file)
    monkeypatch.setattr(stc_app, "_can_edit_cleaner_notify", lambda: True)
    monkeypatch.setattr(wr, "send_chat_card", fc.send_chat_card)
    monkeypatch.setattr(wr, "send_chat_text", fc.send_chat_text)
    monkeypatch.setenv("MHERO_HEROCLAW_URL", "http://127.0.0.1:9017")
    monkeypatch.setenv("MHERO_HEROCLAW_TOKEN", "test-hc-token")

    sent_payloads = []

    def fake_hc_open(req, timeout=15):
        body = json.loads(req.data.decode("utf-8")) if req.data else {}
        if req.full_url.endswith("/api/v1/notify/send"):
            sent_payloads.append(body)
            return io.BytesIO(json.dumps({"ok": True, "notify_ok": True, "todo_ok": True, "external_id": f"hc-{len(sent_payloads)}"}).encode())
        return io.BytesIO(json.dumps({"ok": True}).encode())

    monkeypatch.setattr("urllib.request.urlopen", fake_hc_open)

    store.upsert_rule(
        {
            "id": "cleaner_weekly_report",
            "name": "客户群覆盖与超时统计周报推送",
            "enabled": True,
            "trigger_type": "weekly_coverage_report",
            "delivery_mode": "both",
            "msg_format": "text",
            "recipient_roles": ["group", "national"],
            "custom_recipients": [{"name": "测试收件人", "open_id": "ou_test_weekly"}],
            "group_target": "oc_weekly_text",
            "title_template": "周报（{周期起止}）",
            "body_template": "覆盖率 {覆盖率}",
            "todo_summary_template": "查阅拉群周报（{周期起止}）",
        },
        actor="测试管理员",
    )
    res_weekly = wr.run_weekly_report(WEEK, dry_run=False, **inputs)
    assert not res_weekly["skipped"]
    assert res_weekly["page_url"] == "https://sso-after-sales.m-hero.com/timeout/weekly-reports"
    assert res_weekly["download_url"] == f"https://sso-after-sales.m-hero.com/timeout/weekly-reports/{WEEK}_weekly.xlsx"

    grp_text = [p for p in sent_payloads if p.get("sub_type") == "chat_text"]
    assert len(grp_text) == 1
    assert grp_text[0]["action_url"] == "https://sso-after-sales.m-hero.com/timeout/weekly-reports"
    assert grp_text[0]["action_label"] == "查看拉群周报"
    assert grp_text[0]["buttons"] == [
        {"label": "查看超时统计", "url": "https://sso-after-sales.m-hero.com/timeout/timeout", "type": "primary"},
        {"label": "前往企业微信管理", "url": "https://sso-after-sales.m-hero.com/timeout/", "type": "default"},
        {"label": "下载明细", "url": f"https://sso-after-sales.m-hero.com/timeout/weekly-reports/{WEEK}_weekly.xlsx", "type": "default"},
    ]

    person_both = [p for p in sent_payloads if p.get("open_id") == "ou_test_weekly"]
    assert len(person_both) == 1
    assert person_both[0]["action_url"] == "https://sso-after-sales.m-hero.com/timeout/weekly-reports"
    assert person_both[0]["action_label"] == "查看拉群周报"
    assert person_both[0]["buttons"] == [
        {"label": "查看超时统计", "url": "https://sso-after-sales.m-hero.com/timeout/timeout", "type": "primary"},
        {"label": "前往企业微信管理", "url": "https://sso-after-sales.m-hero.com/timeout/", "type": "default"},
    ]
    assert person_both[0]["todo"]["origin_url"] == "https://sso-after-sales.m-hero.com/timeout/weekly-reports"
    assert person_both[0]["todo"]["origin_title"] == "查看拉群周报"
    assert "https://sso-after-sales.m-hero.com/timeout/weekly-reports" in person_both[0]["todo"]["description"]

    # 4) /api/notifications/test 覆盖全部 3 条规则，均携带对应业务深链接与按钮
    sent_payloads.clear()
    client = stc_app.app.test_client()
    expected_test_links = {
        "cleaner_weekly_report": ("https://sso-after-sales.m-hero.com/timeout/weekly-reports", "查看拉群周报"),
        "cleaner_no_robot_alert": ("https://sso-after-sales.m-hero.com/timeout/", "进入企业微信管理"),
        "cleaner_timeout_alert": ("https://sso-after-sales.m-hero.com/timeout/timeout", "查看超时提醒统计"),
    }
    for rid, (exp_url, exp_label) in expected_test_links.items():
        resp = client.post(
            "/api/notifications/test",
            json={"rule_id": rid, "dry_run": False, "test_open_id": "ou_test_admin", "recipient_name": "测试管理员"},
        )
        assert resp.status_code == 200, resp.get_data(as_text=True)
        payload = sent_payloads[-1]
        assert payload["action_url"] == exp_url
        assert payload["action_label"] == exp_label
        if payload.get("card"):
            btns = [a for el in payload["card"].get("elements", []) if el.get("tag") == "action" for a in el.get("actions", [])]
            assert any(b.get("url") == exp_url and b.get("text", {}).get("content") == exp_label for b in btns)
        if payload.get("todo"):
            assert payload["todo"]["origin_url"] == exp_url
            assert payload["todo"]["origin_title"] == exp_label

    # 5) 直连飞书兜底（未启用 HeroClaw）时，send_chat_text / send_chat_card 同样附带可点击链接/按钮
    monkeypatch.delenv("MHERO_HEROCLAW_URL", raising=False)
    monkeypatch.setenv("FEISHU_APP_ID", "test-app")
    monkeypatch.setenv("FEISHU_APP_SECRET", "test-secret")
    direct_calls = []

    def fake_direct_open(req, timeout=20):
        direct_calls.append(req)
        payload = (
            {"code": 0, "tenant_access_token": "mock-token"}
            if len(direct_calls) % 2 == 1
            else {"code": 0, "data": {"message_id": "direct-id"}}
        )
        return io.BytesIO(json.dumps(payload).encode())

    monkeypatch.setattr(fc.urllib.request, "urlopen", fake_direct_open)
    fc.send_chat_text(
        "oc_direct",
        "周报内容",
        action_url="https://sso-after-sales.m-hero.com/timeout/weekly-reports",
        action_label="查看拉群周报",
    )
    direct_txt = json.loads(json.loads(direct_calls[1].data)["content"])["text"]
    assert "查看拉群周报：https://sso-after-sales.m-hero.com/timeout/weekly-reports" in direct_txt

    fc.send_chat_card(
        "oc_direct",
        {"config": {"wide_screen_mode": True}, "elements": [{"tag": "div", "text": {"tag": "lark_md", "content": "正文"}}]},
        action_url="https://sso-after-sales.m-hero.com/timeout/timeout",
        action_label="查看超时提醒统计",
    )
    direct_card = json.loads(json.loads(direct_calls[3].data)["content"])
    direct_btns = [a for el in direct_card.get("elements", []) if el.get("tag") == "action" for a in el.get("actions", [])]
    assert any(
        b.get("url") == "https://sso-after-sales.m-hero.com/timeout/timeout"
        and b.get("text", {}).get("content") == "查看超时提醒统计"
        for b in direct_btns
    )

    # 6) MHERO_PUBLIC_BASE_URL 覆盖验证
    monkeypatch.setenv("MHERO_PUBLIC_BASE_URL", "https://custom.m-hero.example")
    assert wr.build_weekly_reports_url() == "https://custom.m-hero.example/timeout/weekly-reports"
    assert wr.build_timeout_stats_url() == "https://custom.m-hero.example/timeout/timeout"
    assert wr.build_coverage_home_url() == "https://custom.m-hero.example/timeout/"
