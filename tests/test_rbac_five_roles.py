"""五级用户群体权限与行级/页面级数据隔离 + 1360px/24px 版式对齐单测。

全部使用合成测试数据，覆盖：
1. admin（超级管理员）：完整读写；
2. readonly_admin（只读管理员）：全国全量可读（含规则与通知只读页），零写入（POST/DELETE 全部 403，前端隐藏写控件）；
3. supervisor（督导）：全国可读对标，客户群归属仅本区域可写（跨区目标/跨区原归属均 403，下拉仅开放本区门店），全局规则与通知 403 且导航隐藏；
4. store（门店）：严格按 s.store_codes 行级隔离（含页面/JSON/CSV/XLSX/单店/群详情/上下文，跨店 403，未绑定门店展示空状态不漏全量），零写入；
5. user（普通用户）：仅看汇总统计，客户群/单店/聊天明细/导出/配置全部 403 且隐藏导航与下钻入口；
6. mhero_auth Authenticator 五级角色路由矩阵校验；
7. 1360px / 24px 顶栏与正文对齐及 Impeccable 静态守卫。
"""

from __future__ import annotations

import io
import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from flask import g

import app as stc_app
import groups_client
from mhero_auth.core import AuthConfig, Authenticator, Request as AuthRequest, Session
from national_recipients import NationalRecipientStore
import timeout_algo
from timeout_store import connect

ROOT = Path(__file__).resolve().parent.parent
RULE_30 = "2055182790919555459"
RULE_10 = "2035988283787413634"


def _seed_env(tmp_path: Path, monkeypatch):
    """构造完全合成的多区域、多门店测试环境。"""
    groups_client.reset_cache()

    stores = [
        {"code": "S001", "name": "甲店", "region": "华中区", "status": "active", "store_type": "体验中心"},
        {"code": "S002", "name": "乙店", "region": "华东区", "status": "active", "store_type": "体验中心"},
        {"code": "S003", "name": "丙店", "region": "华中区", "status": "active", "store_type": "服务中心"},
    ]
    export_payload = {
        "stores": stores,
        "store_mappings": {},
        "group_assignments": {
            "room_hz_1": {"status": "assigned", "target_code": "S001", "target_region": "华中区"},
            "room_hd_1": {"status": "assigned", "target_code": "S002", "target_region": "华东区"},
            "room_hz_2": {"status": "assigned", "target_code": "S003", "target_region": "华中区"},
            "room_pending": {"status": "pending", "target_code": "", "target_region": ""},
        },
        "segments": [
            {"slug": "core-stores", "name": "核心门店", "entity_type": "store", "store_codes": ["S001", "S002"]},
        ],
    }
    export_file = tmp_path / "store_groups.json"
    export_file.write_text(json.dumps(export_payload, ensure_ascii=False), encoding="utf-8")

    db_file = tmp_path / "timeout.db"
    conn = timeout_algo.open_db(str(tmp_path), db_path=str(db_file))
    try:
        conn.executemany(
            "INSERT INTO chat_store(room_id, store, theater, group_name, in_robot, create_time) VALUES (?, ?, ?, ?, ?, ?)",
            [
                ("room_hz_1", "甲店", "华中区", "甲店车主群1", 1, "2026-07-01T10:00:00+08:00"),
                ("room_hd_1", "乙店", "华东区", "乙店车主群1", 1, "2026-07-01T11:00:00+08:00"),
                ("room_hz_2", "丙店", "华中区", "丙店车主群1", 1, "2026-07-02T10:00:00+08:00"),
                ("room_pending", "", "华中区", "待分配客户群", 0, "2026-07-03T10:00:00+08:00"),
            ],
        )
        conn.executemany(
            "INSERT INTO timeout_event("
            "msg_id, rule_id, rule_name, room_id, store, theater, created_at, room_name, content, exclude_reason"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("m_hz_1", RULE_30, "30 分钟未回复预警", "room_hz_1", "甲店", "华中区", "2026-07-10 10:00:00", "甲店车主群1", "咨询甲店保养", ""),
                ("m_hd_1", RULE_30, "30 分钟未回复预警", "room_hd_1", "乙店", "华东区", "2026-07-10 11:00:00", "乙店车主群1", "咨询乙店维修", ""),
                ("m_hz_2", RULE_30, "30 分钟未回复预警", "room_hz_2", "丙店", "华中区", "2026-07-11 10:00:00", "丙店车主群1", "咨询丙店交付", ""),
            ],
        )
        conn.commit()
    finally:
        conn.close()

    data_payload = {
        "updated_at": "2026-07-15 12:00:00",
        "summary": {
            "all_total": 4,
            "all_valid": 3,
            "all_invalid": 1,
            "filter_total": 3,
            "filter_valid": 3,
            "filter_invalid": 0,
            "robots": [{"username": "测试机器人", "group_count": 3}],
        },
        "stats": {
            "national": {
                "all": {"group_count": 3, "store_count": 3, "store_stats": {"甲店": 1, "乙店": 1, "丙店": 1}},
                "filter": {"group_count": 3, "store_count": 3, "store_stats": {"甲店": 1, "乙店": 1, "丙店": 1}},
            },
            "after_may1": {
                "all": {"group_count": 3, "store_count": 3, "store_stats": {"甲店": 1, "乙店": 1, "丙店": 1}},
                "filter": {"group_count": 3, "store_count": 3, "store_stats": {"甲店": 1, "乙店": 1, "丙店": 1}},
            },
            "monthly": {
                "months": ["2026-07"],
                "years": ["2026"],
                "data": {
                    "2026-07": {
                        "all": {"group_count": 3, "store_count": 3, "store_stats": {"甲店": 1, "乙店": 1, "丙店": 1}},
                        "filter": {"group_count": 3, "store_count": 3, "store_stats": {"甲店": 1, "乙店": 1, "丙店": 1}},
                    }
                },
            },
        },
    }
    data_file = tmp_path / "data.json"
    data_file.write_text(json.dumps(data_payload, ensure_ascii=False), encoding="utf-8")

    wr_dir = tmp_path / "weekly_reports"
    wr_dir.mkdir()
    (wr_dir / "2026-07-13_weekly.xlsx").write_bytes(b"PK\x03\x04fake-weekly")

    rules_file = tmp_path / "notify_rules.json"
    nr_file = tmp_path / "national_recipients.json"
    contacts_file = tmp_path / "contacts.json"
    contacts_file.write_text(json.dumps({"stores": []}, ensure_ascii=False), encoding="utf-8")

    monkeypatch.setenv("MHERO_GROUPS_EXPORT_PATH", str(export_file))
    monkeypatch.delenv("MHERO_GROUPS_DISABLE", raising=False)
    monkeypatch.setenv("CLEANER_DB_PATH", str(db_file))
    monkeypatch.setenv("CLEANER_DATA_FILE", str(data_file))
    monkeypatch.setenv("CLEANER_NOTIFY_RULES_FILE", str(rules_file))
    monkeypatch.setenv("CLEANER_NATIONAL_RECIPIENTS_FILE", str(nr_file))
    monkeypatch.setenv("MHERO_CONTACTS_EXPORT_PATH", str(contacts_file))
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setitem(stc_app.app.config, "WEEKLY_REPORT_DIR", str(wr_dir))
    monkeypatch.setattr(stc_app, "_national_recipients_store", NationalRecipientStore(nr_file, contacts_path=contacts_file))
    if stc_app._cleaner_notify_store is not None:
        monkeypatch.setattr(stc_app._cleaner_notify_store, "path", rules_file)
    monkeypatch.setattr(stc_app, "maybe_refresh_from_groups_export", lambda **kw: False)
    monkeypatch.setattr(stc_app, "_start_recompute", lambda since: True)
    monkeypatch.setattr(stc_app.stc_live, "group_members", lambda root, rid: [{"userid": "u1", "name": "测试成员", "role": "staff", "role_label": "员工"}])
    monkeypatch.setattr(stc_app.stc_live, "chat_context", lambda root, rid, at, m, msg_id="": {"messages": [{"time": at, "sender": "客户", "role": "customer", "text": "你好", "trigger": True}]})

    all_ga_rows = [
        {"room_id": "room_hz_1", "group_name": "甲店车主群1", "raw_store": "甲店", "status": "assigned", "target_code": "S001", "target_name": "甲店", "target_region": "华中区", "in_robot": 1},
        {"room_id": "room_hd_1", "group_name": "乙店车主群1", "raw_store": "乙店", "status": "assigned", "target_code": "S002", "target_name": "乙店", "target_region": "华东区", "in_robot": 1},
        {"room_id": "room_hz_2", "group_name": "丙店车主群1", "raw_store": "丙店", "status": "assigned", "target_code": "S003", "target_name": "丙店", "target_region": "华中区", "in_robot": 1},
        {"room_id": "room_pending", "group_name": "待分配客户群", "raw_store": "", "status": "pending", "target_code": "", "target_name": "", "target_region": "", "in_robot": 0},
    ]

    def fake_fetch_ga(**kw):
        rows = [dict(r) for r in all_ga_rows]
        if kw.get("store_code"):
            sc = kw["store_code"].upper()
            rows = [r for r in rows if r["target_code"].upper() == sc]
        if kw.get("status"):
            rows = [r for r in rows if r["status"] == kw["status"]]
        return {
            "total": len(rows),
            "page": 1,
            "size": 50,
            "rows": rows,
            "summary": {"groups_total": len(rows), "groups_assigned": sum(1 for r in rows if r["status"] == "assigned"), "groups_pending": sum(1 for r in rows if r["status"] == "pending"), "groups_non_store": 0},
            "stores": list(stores),
            "regions": ["华中区", "华东区"],
        }

    assign_calls = []

    def fake_assign(rid, **kw):
        assign_calls.append(("single", rid, kw))
        return {"ok": True, "group": {"room_id": rid, "target_code": kw.get("target_code")}}

    def fake_batch(rids, **kw):
        assign_calls.append(("batch", list(rids), kw))
        return {"ok": True, "updated": len(rids)}

    monkeypatch.setattr(groups_client, "fetch_group_assignments", fake_fetch_ga)
    monkeypatch.setattr(groups_client, "enrich_group_rows_entities", lambda rows, **kw: rows)
    monkeypatch.setattr(groups_client, "assign_group_remote", fake_assign)
    monkeypatch.setattr(groups_client, "batch_assign_groups_remote", fake_batch)

    groups_client.load_snapshot(force=True)
    return {"assign_calls": assign_calls, "db_file": db_file, "export_file": export_file}


def _with_role(monkeypatch, role: str, *, regions=(), store_codes=(), store_names=(), ga=False):
    """通过 auth.authorize 注入指定角色的真实 mhero_auth.core.Session。"""
    auth = stc_app.app.extensions["mhero_auth"]
    sess = Session(
        sub=f"sub-{role}",
        name=f"user-{role}",
        display=f"测试{role}",
        email="",
        role=role,
        exp=9999999999.0,
        via="session",
        apps=("cleaner",),
        ga=ga,
        regions=tuple(regions),
        store_codes=tuple(store_codes),
        store_names=tuple(store_names),
    )

    def fake_authorize(req):
        return auth._check_role(req, sess)

    monkeypatch.setattr(auth, "authorize", fake_authorize)
    return sess


def test_authenticator_five_roles_route_matrix():
    """验证 mhero_auth Authenticator 对 cleaner 的五级角色路由判定矩阵。"""
    cfg = AuthConfig(
        app_name="cleaner",
        mode="on",
        issuer="https://sso.example.com",
        client_id="cid",
        client_secret="csec",
        base_url="https://app.example.com",
        session_secret="x" * 40,
        admin_paths=list(stc_app.ADMIN_PATHS),
        supervisor_write_paths=list(stc_app.SUPERVISOR_WRITE_PATHS),
        user_get_paths=list(stc_app.USER_GET_PATHS),
    )
    auth = Authenticator(cfg)

    def check(role, method, path, *, ga=False):
        s = Session("u", "u", "u", "", role, 9999999999.0, ga=ga)
        req = AuthRequest(method, path, {}, {}, {}, "127.0.0.1")
        return auth.allowed(req, s)[0]

    # admin 全通
    assert check("admin", "GET", "/admin/rules") is True
    assert check("admin", "POST", "/api/admin/rules") is True
    assert check("admin", "POST", "/api/notifications/rules") is True

    # readonly_admin 全量 GET 通（含 admin_paths），全量写禁
    assert check("readonly_admin", "GET", "/admin/rules") is True
    assert check("readonly_admin", "GET", "/notifications") is True
    assert check("readonly_admin", "GET", "/api/national-recipients") is True
    assert check("readonly_admin", "POST", "/api/admin/rules") is False
    assert check("readonly_admin", "POST", "/api/group-assignments/assign") is False
    assert check("readonly_admin", "POST", "/api/notifications/rules") is False

    # supervisor 禁 admin_paths，写仅限 SUPERVISOR_WRITE_PATHS
    assert check("supervisor", "GET", "/") is True
    assert check("supervisor", "GET", "/stores/S001") is True
    assert check("supervisor", "GET", "/admin/rules") is False
    assert check("supervisor", "GET", "/notifications") is False
    assert check("supervisor", "GET", "/api/national-recipients") is False
    assert check("supervisor", "POST", "/api/group-assignments/assign") is True
    assert check("supervisor", "POST", "/api/score/llm-review") is False

    # store 禁 admin_paths 与所有写，业务 GET 交由行级隔离过滤
    assert check("store", "GET", "/") is True
    assert check("store", "GET", "/stores/S001") is True
    assert check("store", "GET", "/admin/rules") is False
    assert check("store", "GET", "/notifications") is False
    assert check("store", "POST", "/api/group-assignments/assign") is False

    # user 仅汇总 GET，明细/导出/配置/写全禁
    assert check("user", "GET", "/") is True
    assert check("user", "GET", "/timeout") is True
    assert check("user", "GET", "/api/timeout/chart") is True
    assert check("user", "GET", "/score") is True
    assert check("user", "GET", "/theater/华中区") is True
    assert check("user", "GET", "/groups") is False
    assert check("user", "GET", "/group-assignments") is False
    assert check("user", "GET", "/stores/S001") is False
    assert check("user", "GET", "/group/room_hz_1") is False
    assert check("user", "GET", "/api/timeout/events") is False
    assert check("user", "GET", "/api/export-all") is False
    assert check("user", "GET", "/api/score/export.csv") is False
    assert check("user", "GET", "/notifications") is False
    assert check("user", "POST", "/api/group-assignments/assign") is False


def test_readonly_admin_reads_all_and_zero_write(tmp_path, monkeypatch):
    _seed_env(tmp_path, monkeypatch)
    _with_role(monkeypatch, "readonly_admin")
    client = stc_app.app.test_client()

    # 全国全部页面与配置页只读可读
    home = client.get("/")
    assert home.status_code == 200
    home_html = home.get_data(as_text=True)
    for nav_label in ("拉群覆盖", "超时提醒", "群管理", "客户群归属", "超时评分", "通知管理", "统计规则"):
        assert nav_label in home_html
    assert "甲店" in home_html and "乙店" in home_html

    rules_page = client.get("/admin/rules")
    assert rules_page.status_code == 200
    rules_html = rules_page.get_data(as_text=True)
    assert 'id="btn-new"' not in rules_html
    assert 'id="btn-recompute"' not in rules_html
    assert 'data-can-edit="0"' in rules_html

    rules_api = client.get("/api/admin/rules")
    assert rules_api.status_code == 200
    assert rules_api.get_json()["can_edit"] is False

    assert client.get("/notifications").status_code == 200
    assert client.get("/api/notifications/config").get_json()["can_edit"] is False
    nr_resp = client.get("/api/national-recipients")
    assert nr_resp.status_code == 200 and nr_resp.get_json()["can_edit"] is False

    ga_html = client.get("/group-assignments").get_data(as_text=True)
    assert "单条调整" not in ga_html and "ga-import-open-btn" not in ga_html
    assert client.get("/stores/S001").status_code == 200
    assert client.get("/stores/S002").status_code == 200
    assert client.get("/weekly-reports").status_code == 200

    # 零写入：全部写接口返回 403
    assert client.post("/api/group-assignments/assign", json={"room_id": "room_pending", "target_code": "S001"}).status_code == 403
    assert client.post("/api/group-assignments/batch-assign", json={"room_ids": ["room_pending"], "target_code": "S001"}).status_code == 403
    assert client.post("/api/group-assignments/import-order-links", data={"file": (io.BytesIO(b"a,b"), "a.csv")}).status_code == 403
    assert client.post("/api/admin/rules", json={"name": "新规则"}).status_code == 403
    assert client.delete(f"/api/admin/rules/{RULE_10}").status_code == 403
    assert client.post("/api/admin/recompute", json={}).status_code == 403
    assert client.post("/api/notifications/rules", json={"name": "x"}).status_code == 403
    assert client.post("/api/national-recipients", json={"name": "测试人", "phone": "13800001111"}).status_code == 403
    assert client.post("/api/score/llm-review").status_code == 403


def test_supervisor_region_scoped_writes_and_config_forbidden(tmp_path, monkeypatch):
    env = _seed_env(tmp_path, monkeypatch)
    _with_role(monkeypatch, "supervisor", regions=("华中区",))
    client = stc_app.app.test_client()

    # 全国可读对标，导航隐藏「通知管理」「统计规则」
    home_html = client.get("/").get_data(as_text=True)
    assert "甲店" in home_html and "乙店" in home_html
    assert 'href="/notifications"' not in home_html
    assert 'href="/admin/rules"' not in home_html
    assert client.get("/stores/S002").status_code == 200
    assert client.get("/group/room_hd_1").status_code == 200
    assert client.get("/weekly-reports").status_code == 200

    # 全局规则、通知与全国收件人全部 403
    for path in ("/admin/rules", "/api/admin/rules", "/notifications", "/api/notifications/config", "/api/national-recipients"):
        assert client.get(path).status_code == 403, path
    assert client.post("/api/admin/rules", json={"name": "x"}).status_code == 403
    assert client.post("/api/notifications/rules", json={"name": "x"}).status_code == 403
    assert client.post("/api/national-recipients", json={"name": "测试", "phone": "13800001111"}).status_code == 403
    assert client.post("/api/score/llm-review").status_code == 403

    # /group-assignments 前端：指派下拉仅包含本区（华中区）门店，外区（华东区）行锁定不可改派
    ga_resp = client.get("/group-assignments")
    assert ga_resp.status_code == 200
    ga_html = ga_resp.get_data(as_text=True)
    m = re.search(r'<script id="ga-active-stores-json" type="application/json">(.*?)</script>', ga_html, re.S)
    assert m is not None
    assignable = json.loads(m.group(1))
    assert {st["code"] for st in assignable} == {"S001", "S003"}
    assert "非所辖区域" in ga_html

    # 后端写入校验：本区指派成功
    r_ok1 = client.post("/api/group-assignments/assign", json={"room_id": "room_pending", "target_code": "S001", "status": "assigned"})
    assert r_ok1.status_code == 200 and r_ok1.get_json()["ok"] is True
    r_ok2 = client.post("/api/group-assignments/assign", json={"room_id": "room_hz_1", "target_code": "S003", "status": "assigned"})
    assert r_ok2.status_code == 200 and r_ok2.get_json()["ok"] is True
    assert len(env["assign_calls"]) == 2

    # 跨区目标门店指派 -> 403
    r_cross_target = client.post("/api/group-assignments/assign", json={"room_id": "room_pending", "target_code": "S002", "status": "assigned"})
    assert r_cross_target.status_code == 403

    # 跨区改派已归属外区（华东区 S002）的客户群 -> 403（即使目标是本区或置回待分配！）
    r_cross_src1 = client.post("/api/group-assignments/assign", json={"room_id": "room_hd_1", "target_code": "S001", "status": "assigned"})
    assert r_cross_src1.status_code == 403
    r_cross_src2 = client.post("/api/group-assignments/assign", json={"room_id": "room_hd_1", "target_code": "", "status": "pending"})
    assert r_cross_src2.status_code == 403

    # 批量指派混入外区客户群 -> 整批 403
    r_batch_cross = client.post(
        "/api/group-assignments/batch-assign",
        json={"room_ids": ["room_pending", "room_hd_1"], "target_code": "S001", "status": "assigned"},
    )
    assert r_batch_cross.status_code == 403
    # 批量指派全部本区/待分配 -> 200
    r_batch_ok = client.post(
        "/api/group-assignments/batch-assign",
        json={"room_ids": ["room_pending", "room_hz_1"], "target_code": "S003", "status": "assigned"},
    )
    assert r_batch_ok.status_code == 200


def test_store_strict_row_level_isolation_and_zero_write(tmp_path, monkeypatch):
    _seed_env(tmp_path, monkeypatch)
    _with_role(monkeypatch, "store", store_codes=("S001",), store_names=("甲店",))
    client = stc_app.app.test_client()

    # 1) 首页严格只含甲店，不泄露乙店/丙店（包括内联月度 JSON）
    home_html = client.get("/").get_data(as_text=True)
    assert "甲店" in home_html
    assert "乙店" not in home_html and "丙店" not in home_html
    assert 'href="/notifications"' not in home_html
    assert 'href="/admin/rules"' not in home_html

    # 2) CSV 导出仅含甲店
    exp_all = client.get("/api/export-all").get_data(as_text=True)
    assert "甲店" in exp_all and "乙店" not in exp_all and "丙店" not in exp_all
    exp_nat = client.get("/api/export?scope=national&dataset=all").get_data(as_text=True)
    assert "甲店" in exp_nat and "乙店" not in exp_nat and "丙店" not in exp_nat

    # 3) 超时统计 / 元数据 / 导出 / 事件明细仅含甲店
    meta = client.get("/api/timeout/meta").get_json()
    assert [s["name"] for s in meta["stores"]] == ["甲店"]
    chart = client.get("/api/timeout/chart?start=2026-07-01&end=2026-07-31").get_json()
    assert [s["store"] for s in chart["stores"]] == ["甲店"]
    assert chart["totals"]["messages"] == 1
    t_exp = client.get("/api/timeout/export?start=2026-07-01&end=2026-07-31").get_data(as_text=True)
    assert "甲店" in t_exp and "乙店" not in t_exp and "丙店" not in t_exp
    evs = client.get("/api/timeout/events?start=2026-07-01&end=2026-07-31").get_json()
    assert evs["total"] == 1 and [e["store"] for e in evs["events"]] == ["甲店"]
    assert client.get("/api/timeout/events?store=乙店&start=2026-07-01&end=2026-07-31").status_code == 403
    assert client.get("/api/timeout/events?room_id=room_hd_1&start=2026-07-01&end=2026-07-31").status_code == 403

    # 4) 评分页与导出仅含甲店
    score_html = client.get("/score?start=2026-07-01&end=2026-07-31").get_data(as_text=True)
    assert "甲店" in score_html and "乙店" not in score_html and "丙店" not in score_html
    sc_csv = client.get("/api/score/export.csv?start=2026-07-01&end=2026-07-31").get_data(as_text=True)
    assert "甲店" in sc_csv and "乙店" not in sc_csv and "丙店" not in sc_csv
    assert client.get("/score/store?name=甲店&start=2026-07-01&end=2026-07-31").status_code == 200
    assert client.get("/score/store?name=乙店&start=2026-07-01&end=2026-07-31").status_code == 403

    # 5) 单店页 / 群详情 / 战区页：本店 200，非绑定门店/群/外区 403
    assert client.get("/stores/S001?start=2026-07-01&end=2026-07-31").status_code == 200
    assert client.get("/stores/S002?start=2026-07-01&end=2026-07-31").status_code == 403
    assert client.get("/stores/S003?start=2026-07-01&end=2026-07-31").status_code == 403
    assert client.get("/store/乙店?start=2026-07-01&end=2026-07-31").status_code == 403
    assert client.get("/group/room_hz_1?start=2026-07-01&end=2026-07-31").status_code == 200
    assert client.get("/group/room_hd_1?start=2026-07-01&end=2026-07-31").status_code == 403
    assert client.get("/group/room_pending?start=2026-07-01&end=2026-07-31").status_code == 403
    assert client.get("/api/group/room_hz_1/members").status_code == 200
    assert client.get("/api/group/room_hd_1/members").status_code == 403
    assert client.get("/api/timeout/context?room_id=room_hd_1&at=2026-07-10%2011:00:00").status_code == 403
    th_ok = client.get("/theater/华中区?start=2026-07-01&end=2026-07-31")
    assert th_ok.status_code == 200
    th_html = th_ok.get_data(as_text=True)
    assert "甲店" in th_html and "丙店" not in th_html and "待分配客户群" not in th_html
    assert client.get("/theater/华东区?start=2026-07-01&end=2026-07-31").status_code == 403

    # 6) 群管理与客户群归属：仅返回本店群且只读
    gl = client.get("/api/groups/list").get_json()
    assert gl["total"] == 1 and [r["room_id"] for r in gl["rows"]] == ["room_hz_1"]
    gk = client.get("/api/groups/keyword?keyword=群").get_json()
    assert gk["total"] == 1 and [r["store"] for r in gk["by_store"]] == ["甲店"]
    ga_html = client.get("/group-assignments").get_data(as_text=True)
    assert "甲店车主群1" in ga_html and "乙店车主群1" not in ga_html and "单条调整" not in ga_html
    assert client.get("/group-assignments?store_code=S002").status_code == 403

    # 7) 全量周报、规则、通知与所有写接口全部 403
    for path in ("/weekly-reports", "/admin/rules", "/notifications", "/api/national-recipients"):
        assert client.get(path).status_code == 403, path
    assert client.post("/api/group-assignments/assign", json={"room_id": "room_hz_1", "target_code": "S001"}).status_code == 403
    assert client.post("/api/admin/rules", json={"name": "x"}).status_code == 403


def test_store_empty_binding_shows_empty_state_never_leaks_nationwide(tmp_path, monkeypatch):
    _seed_env(tmp_path, monkeypatch)
    _with_role(monkeypatch, "store", store_codes=(), store_names=())
    client = stc_app.app.test_client()

    # 未绑定门店：所有列表页显示友好空状态，严禁泄露任何门店数据
    for path in ("/", "/timeout", "/score", "/groups", "/group-assignments"):
        resp = client.get(path)
        assert resp.status_code == 200, path
        html = resp.get_data(as_text=True)
        assert "尚未绑定门店" in html
        for leaked in ("甲店", "乙店", "丙店", "room_hz_1"):
            assert leaked not in html, (path, leaked)

    assert client.get("/api/timeout/meta").get_json()["stores"] == []
    assert client.get("/api/timeout/chart?start=2026-07-01&end=2026-07-31").get_json()["stores"] == []
    assert client.get("/api/timeout/events?start=2026-07-01&end=2026-07-31").get_json()["total"] == 0
    assert client.get("/api/groups/list").get_json()["total"] == 0
    assert client.get("/api/groups/keyword?keyword=群").get_json()["total"] == 0

    for blocked in (
        "/stores/S001",
        "/group/room_hz_1",
        "/score/store?name=甲店",
        "/theater/华中区",
        "/api/export-all",
        "/api/export",
        "/api/timeout/export",
        "/api/score/export.csv",
        "/api/groups/list/export",
    ):
        assert client.get(blocked).status_code == 403, blocked


def test_user_summary_only_and_details_exports_forbidden(tmp_path, monkeypatch):
    _seed_env(tmp_path, monkeypatch)
    _with_role(monkeypatch, "user")
    client = stc_app.app.test_client()

    # 允许查看全国/区域/门店汇总统计，但隐藏明细导航、导出按钮与下钻链接
    home = client.get("/")
    assert home.status_code == 200
    home_html = home.get_data(as_text=True)
    assert "甲店" in home_html and "乙店" in home_html
    for hidden_nav in ('href="/groups"', 'href="/group-assignments"', 'href="/notifications"', 'href="/admin/rules"'):
        assert hidden_nav not in home_html
    assert "/api/export" not in home_html
    assert "/stores/" not in home_html
    assert "window.CAN_VIEW_DETAILS = false;" in home_html

    th = client.get("/theater/华中区?start=2026-07-01&end=2026-07-31")
    assert th.status_code == 200
    th_html = th.get_data(as_text=True)
    assert "甲店" in th_html
    assert "/stores/" not in th_html and "/score/store" not in th_html and "未归店群" not in th_html

    to = client.get("/timeout?start=2026-07-01&end=2026-07-31")
    assert to.status_code == 200
    to_html = to.get_data(as_text=True)
    assert 'id="export-link"' not in to_html
    assert 'data-can-details="0"' in to_html
    assert client.get("/api/timeout/meta").status_code == 200
    assert client.get("/api/timeout/chart?start=2026-07-01&end=2026-07-31").status_code == 200

    sc = client.get("/score?start=2026-07-01&end=2026-07-31")
    assert sc.status_code == 200
    sc_html = sc.get_data(as_text=True)
    assert "甲店" in sc_html
    assert "/api/score/export" not in sc_html
    assert "/stores/" not in sc_html and "/score/store" not in sc_html

    # 所有客户群/单店/聊天明细/导出/配置/写接口全部 403
    for path in (
        "/groups",
        "/api/groups/list",
        "/api/groups/list/export",
        "/api/groups/keyword?keyword=群",
        "/api/groups/keyword/export?keyword=群",
        "/group-assignments",
        "/group/room_hz_1",
        "/api/group/room_hz_1/context?at=2026-07-10%2010:00:00",
        "/api/group/room_hz_1/members",
        "/stores/S001",
        "/store/甲店",
        "/coverage/store?name=甲店",
        "/score/store?name=甲店",
        "/api/timeout/events",
        "/api/timeout/context?room_id=room_hz_1&at=2026-07-10%2010:00:00",
        "/api/timeout/export",
        "/api/export",
        "/api/export-all",
        "/api/score/export.csv",
        "/api/score/export.xlsx",
        "/weekly-reports",
        "/admin/rules",
        "/api/admin/rules",
        "/notifications",
        "/api/notifications/config",
        "/api/national-recipients",
    ):
        assert client.get(path).status_code == 403, path

    assert client.post("/api/group-assignments/assign", json={"room_id": "room_pending", "target_code": "S001"}).status_code == 403
    assert client.post("/api/score/llm-review").status_code == 403


def test_layout_alignment_1360px_24px_and_impeccable_guards():
    """验证顶栏与正文严格对齐 1360px/24px 且移除旧 1200px 覆盖，满足 Impeccable 守卫。"""
    ds_css = (ROOT / "ds/antd-lite.css").read_text(encoding="utf-8")
    assert "--ds-page-max: 1360px;" in ds_css
    assert "--ds-page-pad: 24px;" in ds_css
    assert "--ant-header-height: 56px;" in ds_css
    assert ".ds-nav" in ds_css

    style_css = (ROOT / "static/css/style.css").read_text(encoding="utf-8")
    assert "max-width: 1200px" not in style_css
    assert "max-width: 1280px" not in style_css
    assert "padding: 7px 38px 7px 12px" in style_css

    for p in list((ROOT / "templates").glob("*.html")) + list((ROOT / "static/css").glob("*.css")):
        txt = p.read_text(encoding="utf-8")
        assert "▼" not in txt and "▾" not in txt, p.name
        assert "ant-page-header-sub" not in txt, p.name
