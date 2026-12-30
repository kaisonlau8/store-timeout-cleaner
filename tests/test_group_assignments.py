"""企业微信管理更名、客户群归属页面/透传/权限及门店别名索引测试。"""

from __future__ import annotations

import io
import json
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from flask import g

import app as stc_app
import groups_client

ROOT = Path(__file__).resolve().parent.parent


def test_brand_renamed_to_wecom_management_across_all_templates():
    old_names = ("超时机器人统计", "门店超时提醒机器人统计控制台", "超时提醒机器人统计", "超时统计控制台")
    full_pages = sorted(p for p in (ROOT / "templates").glob("*.html") if not p.name.startswith("_"))
    assert len(full_pages) >= 13
    for path in full_pages:
        text = path.read_text(encoding="utf-8")
        assert "企业微信管理</a>" in text, f"{path.name} missing new brand name"
        assert "ant-page-header-sub" not in text, f"{path.name} leaked ant-page-header-sub"
        assert "▼" not in text and "▾" not in text, f"{path.name} leaked solid triangle"
        for old in old_names:
            assert old not in text, f"{path.name} still contains {old!r}"


def test_groups_client_indexes_store_aliases_and_hot_reloads(tmp_path, monkeypatch):
    snap_path = tmp_path / "store_groups.json"
    snap_path.write_text(
        json.dumps(
            {
                "stores": [
                    {
                        "code": "S001",
                        "name": "武汉猛士光谷用户中心",
                        "region": "华中区",
                        "aliases": ["武汉光谷体验店", "光谷老店（T）"],
                    }
                ],
                "store_mappings": {},
                "group_assignments": {},
                "segments": [],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("MHERO_GROUPS_EXPORT_PATH", str(snap_path))
    monkeypatch.delenv("MHERO_GROUPS_DISABLE", raising=False)
    groups_client.reset_cache()

    hit1 = groups_client.resolve_store("武汉光谷体验店")
    assert hit1 == {"code": "S001", "name": "武汉猛士光谷用户中心", "region": "华中区", "status": "mapped"}
    hit2 = groups_client.resolve_store("光谷老店")
    assert hit2 == {"code": "S001", "name": "武汉猛士光谷用户中心", "region": "华中区", "status": "mapped"}
    assert groups_client.resolve_group("wr_unknown", raw_store="武汉光谷体验店") == (
        "武汉猛士光谷用户中心",
        "华中区",
    )

    # 修改 store_groups.json 增加新别名后，无需 reset_cache 立即热感知
    snap_path.write_text(
        json.dumps(
            {
                "stores": [
                    {
                        "code": "S001",
                        "name": "武汉猛士光谷用户中心",
                        "region": "华中区",
                        "aliases": ["武汉光谷体验店", "光谷新别名"],
                    }
                ],
                "store_mappings": {},
                "group_assignments": {},
                "segments": [],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    assert groups_client.resolve_store("光谷新别名") == {
        "code": "S001",
        "name": "武汉猛士光谷用户中心",
        "region": "华中区",
        "status": "mapped",
    }
    groups_client.reset_cache()


def _sample_groups_api_payload():
    return {
        "total": 2,
        "page": 1,
        "size": 50,
        "summary": {
            "groups_total": 120,
            "groups_assigned": 100,
            "groups_pending": 15,
            "groups_non_store": 5,
        },
        "regions": ["华北区", "华东区", "华南区", "华中区", "西南区", "西北区"],
        "stores": [
            {"code": "S001", "name": "武汉猛士光谷用户中心", "region": "华中区", "city": "武汉"},
            {"code": "S002", "name": "上海猛士体验中心", "region": "华东区", "city": "上海"},
        ],
        "rows": [
            {
                "room_id": "wr_demo_001",
                "group_name": "猛士917光谷车主服务群",
                "raw_store": "武汉光谷老店",
                "owner_name": "张店长",
                "owner_dept": "华中区",
                "member_count": 12,
                "in_robot": 1,
                "status": "pending",
                "target_code": "",
                "target_name": "",
                "target_region": "",
                "linked_vins": [{"vin": "LDP91700000001234"}],
                "series": ["917"],
                "evidence": {"candidates": [{"code": "S001"}]},
            },
            {
                "room_id": "wr_demo_002",
                "group_name": "上海VIP客户群",
                "raw_store": "上海体验中心",
                "owner_name": "李经理",
                "owner_dept": "华东区",
                "member_count": 8,
                "in_robot": 0,
                "status": "assigned",
                "target_code": "S002",
                "target_name": "上海猛士体验中心",
                "target_region": "华东区",
                "linked_vins": [],
                "series": [],
                "evidence": {},
            },
        ],
    }


def test_group_assignments_page_filters_assign_and_rbac(monkeypatch):
    monkeypatch.setenv("MHERO_GROUPS_URL", "http://127.0.0.1:9016")
    monkeypatch.setenv("MHERO_GROUPS_TOKEN", "test-groups-secret-token")
    monkeypatch.delenv("MHERO_GROUPS_DISABLE", raising=False)

    captured = []

    def fake_urlopen(req, timeout=8.0):
        url = req.full_url
        method = req.get_method()
        headers = {k.lower(): v for k, v in req.header_items()}
        body = json.loads(req.data.decode("utf-8")) if req.data else None
        captured.append({"url": url, "method": method, "headers": headers, "body": body})
        if method == "GET" and "/api/v1/groups" in url:
            return io.BytesIO(json.dumps(_sample_groups_api_payload(), ensure_ascii=False).encode("utf-8"))
        if method == "POST" and "/api/v1/groups/batch-assign" in url:
            return io.BytesIO(json.dumps({"ok": True, "updated": len(body["room_ids"])}).encode("utf-8"))
        if method == "POST" and "/assign" in url:
            return io.BytesIO(json.dumps({"ok": True, "group": {"room_id": "wr_demo_001"}}).encode("utf-8"))
        raise AssertionError(f"unexpected request: {method} {url}")

    refresh_calls = []
    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    monkeypatch.setattr(
        stc_app,
        "maybe_refresh_from_groups_export",
        lambda **kw: refresh_calls.append(kw) or True,
    )

    client = stc_app.app.test_client()

    # 1) GET 渲染与筛选透传
    resp = client.get(
        "/group-assignments",
        query_string={
            "status": "pending",
            "region": "华中区",
            "store_code": "S001",
            "raw_store": "武汉光谷老店",
            "robot": "1",
            "q": "光谷",
            "page": "2",
        },
    )
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert "<title>客户群归属 · 企业微信管理</title>" in html
    assert "猛士917光谷车主服务群" in html
    assert "待人工分配（15）" in html
    assert "查看全部（120）" in html
    assert "群 ID：" not in html
    assert "归属方式" not in html and "匹配路径" not in html
    assert "▼" not in html and "▾" not in html
    # 验证透传给 m-hero-groups 的查询参数与 Bearer 鉴权头
    get_req = captured[0]
    qs = parse_qs(urlsplit(get_req["url"]).query)
    assert qs["status"] == ["pending"]
    assert qs["region"] == ["华中区"]
    assert qs["store_code"] == ["S001"]
    assert qs["raw_store"] == ["武汉光谷老店"]
    assert qs["robot"] == ["1"]
    assert qs["q"] == ["光谷"]
    assert qs["page"] == ["2"]
    assert get_req["headers"]["authorization"] == "Bearer test-groups-secret-token"
    assert get_req["headers"]["x-mhero-token"] == "test-groups-secret-token"

    # 2) 单条指派（JSON API）透传 + 立即同步刷新本地库
    captured.clear()
    refresh_calls.clear()
    r_assign = client.post(
        "/api/group-assignments/assign",
        json={"room_id": "wr_demo_001", "target_code": "S001", "status": "assigned"},
    )
    assert r_assign.status_code == 200 and r_assign.get_json()["ok"] is True
    assert captured[0]["method"] == "POST"
    assert captured[0]["url"].endswith("/api/v1/groups/wr_demo_001/assign")
    assert captured[0]["body"]["target_code"] == "S001"
    assert captured[0]["body"]["status"] == "assigned"
    assert captured[0]["headers"]["authorization"] == "Bearer test-groups-secret-token"
    assert refresh_calls == [{"min_interval": 0.0, "async_run": False, "force": True}]

    # 非门店标记归一化
    captured.clear()
    r_non = client.post(
        "/api/group-assignments/assign",
        json={"room_id": "wr_demo_001", "target_code": "__non_store__", "status": "assigned"},
    )
    assert r_non.status_code == 200
    assert captured[0]["body"]["target_code"] == ""
    assert captured[0]["body"]["status"] == "non_store"

    # 3) 批量指派（JSON API）透传 + 立即同步刷新本地库
    captured.clear()
    refresh_calls.clear()
    r_batch = client.post(
        "/api/group-assignments/batch-assign",
        json={"room_ids": ["wr_demo_001", "wr_demo_002"], "target_code": "S002", "status": "assigned", "note": "批量核对"},
    )
    assert r_batch.status_code == 200 and r_batch.get_json() == {"ok": True, "updated": 2}
    assert captured[0]["url"].endswith("/api/v1/groups/batch-assign")
    assert captured[0]["body"]["room_ids"] == ["wr_demo_001", "wr_demo_002"]
    assert captured[0]["body"]["target_code"] == "S002"
    assert captured[0]["body"]["note"] == "批量核对"
    assert refresh_calls == [{"min_interval": 0.0, "async_run": False, "force": True}]

    # 空列表校验返回 400
    assert client.post("/api/group-assignments/batch-assign", json={"room_ids": []}).status_code == 400

    # 4) 权限边界：admin 与 supervisor 均可编辑；readonly_admin 与 user 禁止编辑（403）
    for role, expected in (("admin", True), ("supervisor", True), ("readonly_admin", False), ("user", False)):
        with stc_app.app.test_request_context("/group-assignments"):
            g.mhero_session = SimpleNamespace(role=role, ga=False, display=f"测试{role}", name=role)
            assert stc_app._can_edit_group_assignments() is expected

    # 验证 supervisor 写路径白名单配置完整
    assert set(stc_app.SUPERVISOR_WRITE_PATHS) == {
        "/group-assignments/assign",
        "/group-assignments/batch-assign",
        "/api/group-assignments/assign",
        "/api/group-assignments/batch-assign",
        "/api/group-assignments/import-order-links",
    }

    # 只读态下隐藏编辑列且所有写接口返回 403
    monkeypatch.setattr(stc_app, "_can_edit_group_assignments", lambda: False)
    ro_html = client.get("/group-assignments").get_data(as_text=True)
    assert "单条调整" not in ro_html and "确认批量指派" not in ro_html
    assert client.post("/api/group-assignments/assign", json={"room_id": "wr_demo_001", "target_code": "S001"}).status_code == 403
    assert client.post("/group-assignments/assign", data={"room_id": "wr_demo_001", "target_code": "S001"}).status_code == 403
    assert client.post("/api/group-assignments/batch-assign", json={"room_ids": ["wr_demo_001"], "target_code": "S001"}).status_code == 403
    assert client.post("/group-assignments/batch-assign", data={"room_ids": ["wr_demo_001"], "target_code": "S001"}).status_code == 403


def _seed_synthetic_groups_db(db_path: Path) -> None:
    import sqlite3

    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
            CREATE TABLE canonical_stores (
                code TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                region TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE owner_profiles (
                owner_id TEXT PRIMARY KEY,
                customer_name TEXT NOT NULL DEFAULT '',
                name_masked TEXT NOT NULL DEFAULT '',
                phone TEXT NOT NULL DEFAULT '',
                primary_store_code TEXT NOT NULL DEFAULT '',
                primary_store_name TEXT NOT NULL DEFAULT '',
                primary_region TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE vehicle_attribution (
                vin TEXT PRIMARY KEY,
                plate TEXT NOT NULL DEFAULT '',
                owner_id TEXT NOT NULL DEFAULT '',
                owner_name TEXT NOT NULL DEFAULT '',
                owner_name_masked TEXT NOT NULL DEFAULT '',
                user_id TEXT NOT NULL DEFAULT '',
                user_name TEXT NOT NULL DEFAULT '',
                user_name_masked TEXT NOT NULL DEFAULT '',
                aftersales_series TEXT NOT NULL DEFAULT '',
                series TEXT NOT NULL DEFAULT '',
                model TEXT NOT NULL DEFAULT '',
                target_code TEXT NOT NULL DEFAULT '',
                own_store_code TEXT NOT NULL DEFAULT '',
                own_store_name TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE group_assignments (
                room_id TEXT PRIMARY KEY,
                group_name TEXT NOT NULL DEFAULT '',
                linked_vins_json TEXT NOT NULL DEFAULT '[]',
                linked_owners_json TEXT NOT NULL DEFAULT '[]',
                series_json TEXT NOT NULL DEFAULT '[]'
            );
            """
        )
        conn.execute(
            "INSERT INTO canonical_stores(code, name, region) VALUES (?, ?, ?)",
            ("S001", "武汉猛士光谷用户中心", "华中区"),
        )
        conn.executemany(
            "INSERT INTO owner_profiles(owner_id, customer_name, phone, primary_store_code, primary_store_name, primary_region) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [
                ("C_SYN_001", "林致远", "13900001234", "S001", "武汉猛士光谷用户中心", "华中区"),
                ("C_SYN_002", "周海岚", "13900005678", "S001", "武汉猛士光谷用户中心", "华中区"),
                ("C_SYN_NONAME", "", "", "S001", "武汉猛士光谷用户中心", "华中区"),
            ],
        )
        conn.executemany(
            "INSERT INTO vehicle_attribution(vin, plate, owner_id, owner_name, aftersales_series, model, target_code) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                ("LDP917SYN00001234", "鄂A91701", "C_SYN_001", "林致远", "917", "猛士917 增程版", "S001"),
                ("LDP817SYN00005678", "鄂A81702", "C_SYN_002", "周海岚", "全新M817", "全新M817 越野版", "S001"),
            ],
        )
        conn.execute(
            "INSERT INTO group_assignments(room_id, group_name, linked_vins_json, linked_owners_json, series_json) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                "wr_syn_room_01",
                "光谷猛士车主专属群",
                json.dumps(
                    [
                        {"vin": "LDP917SYN00001234", "via": "ykyd:link"},
                        {"vin": "LDP817SYN00005678", "via": "plate:鄂A81702"},
                    ],
                    ensure_ascii=False,
                ),
                json.dumps(["C_SYN_001", "C_SYN_NONAME"], ensure_ascii=False),
                json.dumps(["917", "全新M817"], ensure_ascii=False),
            ),
        )
        conn.commit()
    finally:
        conn.close()


def test_entity_profile_links_across_group_assignments_detail_and_list(tmp_path, monkeypatch):
    import shutil
    import subprocess
    from timeout_store import connect as open_timeout_db, replace_context

    sg_db = tmp_path / "store_groups.sqlite3"
    _seed_synthetic_groups_db(sg_db)

    monkeypatch.setenv("MHERO_GROUPS_DB_PATH", str(sg_db))
    monkeypatch.setenv("MHERO_GROUPS_URL", "http://127.0.0.1:9016")
    monkeypatch.setenv("MHERO_GROUPS_TOKEN", "test-groups-token")
    monkeypatch.delenv("MHERO_GROUPS_DISABLE", raising=False)
    monkeypatch.delenv("MHERO_PUBLIC_BASE_URL", raising=False)

    # 1) /group-assignments：关联车辆全部直链 /segments/vehicles/<vin>，关联车主展示姓名（无名回退客户编号）直链 /segments/owners/<owner_id>
    api_payload = _sample_groups_api_payload()
    api_payload["rows"][0].update(
        {
            "room_id": "wr_syn_room_01",
            "group_name": "光谷猛士车主专属群",
            "linked_vins": [
                {"vin": "ldp917syn00001234", "via": "ykyd:link"},
                {"vin": "LDP817SYN00005678", "via": "plate:鄂A81702"},
            ],
            "linked_owners": ["C_SYN_001", "C_SYN_NONAME"],
        }
    )

    def fake_urlopen(req, timeout=8.0):
        if req.get_method() == "GET" and "/api/v1/groups" in req.full_url:
            return io.BytesIO(json.dumps(api_payload, ensure_ascii=False).encode("utf-8"))
        raise AssertionError(f"unexpected request: {req.get_method()} {req.full_url}")

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    client = stc_app.app.test_client()

    # 公网网关 Host 下链接直达 https://sso-after-sales.m-hero.com/segments/...
    ga_resp = client.get("/group-assignments", headers={"X-Forwarded-Host": "sso-after-sales.m-hero.com"})
    assert ga_resp.status_code == 200
    ga_html = ga_resp.get_data(as_text=True)
    assert "<th>关联车主</th>" in ga_html
    assert "<th>关联车辆</th>" in ga_html
    assert 'href="https://sso-after-sales.m-hero.com/segments/vehicles/LDP917SYN00001234" target="_blank" rel="noopener" data-ds-link="off">LDP917SYN00001234</a>' in ga_html
    assert 'href="https://sso-after-sales.m-hero.com/segments/vehicles/LDP817SYN00005678" target="_blank" rel="noopener" data-ds-link="off">LDP817SYN00005678</a>' in ga_html
    assert 'href="https://sso-after-sales.m-hero.com/segments/owners/C_SYN_001" target="_blank" rel="noopener" data-ds-link="off">林致远</a>' in ga_html
    assert 'href="https://sso-after-sales.m-hero.com/segments/owners/C_SYN_002" target="_blank" rel="noopener" data-ds-link="off">周海岚</a>' in ga_html
    assert 'href="https://sso-after-sales.m-hero.com/segments/owners/C_SYN_NONAME" target="_blank" rel="noopener" data-ds-link="off">C_SYN_NONAME</a>' in ga_html
    # 严禁暴露手机号、内部 via 途径、实心倒三角与自述副标题
    ga_body = ga_html.split("<body>", 1)[1]
    assert "13900001234" not in ga_html and "13900005678" not in ga_html
    assert "ykyd:" not in ga_html and "owner_ewid" not in ga_html
    assert "▼" not in ga_html and "▾" not in ga_html and "ant-page-header-sub" not in ga_body

    # 本地开发 Host 下链接自动指向 MHERO_GROUPS_URL（http://127.0.0.1:9016）
    ga_local = client.get("/group-assignments", headers={"Host": "127.0.0.1:5001"}).get_data(as_text=True)
    assert 'href="http://127.0.0.1:9016/vehicles/LDP917SYN00001234"' in ga_local
    assert 'href="http://127.0.0.1:9016/owners/C_SYN_001"' in ga_local

    # 2) /group/<room_id> 与 /groups + /api/groups/list 双向闭环
    import timeout_algo

    timeout_db = tmp_path / "timeout.db"
    tconn = open_timeout_db(str(timeout_db))
    try:
        replace_context(
            tconn,
            robot_chat_ids=["wr_syn_room_01"],
            employee_ids=[],
            group_rows=[
                {
                    "group_id": "wr_syn_room_01",
                    "group_name": "光谷猛士车主专属群",
                    "store": "武汉猛士光谷用户中心",
                    "theater": "华中区",
                    "create_time": "2026-06-01T10:00:00+08:00",
                },
                {
                    "group_id": "wr_syn_room_02",
                    "group_name": "无关联普通群",
                    "store": "武汉猛士光谷用户中心",
                    "theater": "华中区",
                    "create_time": "2026-06-02T10:00:00+08:00",
                },
            ],
        )
        tconn.commit()
    finally:
        tconn.close()
    timeout_algo.open_db(str(tmp_path)).close()
    monkeypatch.setenv("CLEANER_DB_PATH", str(timeout_db))

    grp_resp = client.get("/group/wr_syn_room_01", headers={"X-Forwarded-Host": "sso-after-sales.m-hero.com"})
    assert grp_resp.status_code == 200
    grp_html = grp_resp.get_data(as_text=True)
    assert "关联车主" in grp_html and "关联车辆" in grp_html
    assert 'href="https://sso-after-sales.m-hero.com/segments/owners/C_SYN_001" target="_blank" rel="noopener" data-ds-link="off">林致远</a>' in grp_html
    assert 'href="https://sso-after-sales.m-hero.com/segments/owners/C_SYN_002" target="_blank" rel="noopener" data-ds-link="off">周海岚</a>' in grp_html
    assert 'href="https://sso-after-sales.m-hero.com/segments/owners/C_SYN_NONAME" target="_blank" rel="noopener" data-ds-link="off">C_SYN_NONAME</a>' in grp_html
    assert 'href="https://sso-after-sales.m-hero.com/segments/vehicles/LDP917SYN00001234" target="_blank" rel="noopener" data-ds-link="off">LDP917SYN00001234 · 鄂A91701</a>' in grp_html
    assert 'href="https://sso-after-sales.m-hero.com/segments/vehicles/LDP817SYN00005678" target="_blank" rel="noopener" data-ds-link="off">LDP817SYN00005678 · 鄂A81702</a>' in grp_html
    assert "群 ID：" not in grp_html and "13900001234" not in grp_html and "ykyd:" not in grp_html

    # 无关联实体的群不渲染多余卡片
    grp_empty_html = client.get("/group/wr_syn_room_02", headers={"X-Forwarded-Host": "sso-after-sales.m-hero.com"}).get_data(as_text=True)
    assert 'class="group-entity-card"' not in grp_empty_html

    # /groups 与 /api/groups/list 返回带直链的关联车主与车辆
    groups_html = client.get("/groups").get_data(as_text=True)
    assert "<th>关联车主</th>" in groups_html and "<th>关联车辆</th>" in groups_html
    list_data = client.get("/api/groups/list", headers={"X-Forwarded-Host": "sso-after-sales.m-hero.com"}).get_json()
    row_by_id = {r["room_id"]: r for r in list_data["rows"]}
    r1 = row_by_id["wr_syn_room_01"]
    assert any(o["owner_id"] == "C_SYN_001" and o["name"] == "林致远" and o["owner_url"] == "https://sso-after-sales.m-hero.com/segments/owners/C_SYN_001" for o in r1["linked_owners"])
    assert any(v["vin"] == "LDP917SYN00001234" and v["vehicle_url"] == "https://sso-after-sales.m-hero.com/segments/vehicles/LDP917SYN00001234" for v in r1["linked_vehicles"])
    assert "13900001234" not in json.dumps(list_data, ensure_ascii=False)
    assert row_by_id["wr_syn_room_02"]["linked_owners"] == []
    assert row_by_id["wr_syn_room_02"]["linked_vehicles"] == []

    # 3) 优雅降级：关闭或缺失数据库时不报错，返回空关联且 URL 构造仍可用
    monkeypatch.setenv("MHERO_GROUPS_DISABLE", "1")
    assert groups_client.load_group_entities("wr_syn_room_01") == {"owners": [], "vehicles": []}
    assert groups_client.owner_profile_url("C_SYN_001") == "https://sso-after-sales.m-hero.com/segments/owners/C_SYN_001"
    assert groups_client.vehicle_profile_url("ldp917syn00001234") == "https://sso-after-sales.m-hero.com/segments/vehicles/LDP917SYN00001234"

    # 4) 验证 groups-list.js 渲染关联车主与车辆直链
    node = shutil.which("node")
    if node:
        script = """
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(SOURCE, 'utf8');
const tbody = { innerHTML: '' };
function mkEl() {
    return {
        value: '', href: '', innerHTML: '', textContent: '', children: [],
        classList: { toggle() {} }, setAttribute() {},
        appendChild(c) { this.children.push(c); },
        addEventListener() {}
    };
}
const ids = [
    'list-q', 'list-theater-select', 'list-store-q', 'list-robot-select',
    'groups-list-query', 'groups-list-export', 'groups-list-next', 'groups-list-prev',
    'groups-list-page-info', 'groups-list-error', 'groups-list-table-wrap', 'groups-list-empty'
];
const elements = Object.fromEntries(ids.map((id) => [id, mkEl()]));
const ctx = {
    URLSearchParams, window: {},
    location: { pathname: '/groups', search: '' },
    history: { replaceState() {} },
    document: {
        readyState: 'complete',
        getElementById: (id) => elements[id] || null,
        querySelectorAll: () => [],
        querySelector: (sel) => (sel === '#groups-list-table tbody' ? tbody : mkEl()),
        createElement: () => mkEl()
    },
    fetch: async () => ({
        ok: true,
        json: async () => ({
            rows: [{
                room_id: 'wr_syn_room_01',
                group_name: '光谷猛士车主专属群',
                store: '武汉猛士光谷用户中心',
                theater: '华中区',
                in_robot: 1,
                owner_name: '张店长',
                member_count: 8,
                create_time: '2026-06-01',
                linked_owners: [
                    { owner_id: 'C_SYN_001', name: '林致远', owner_url: 'https://sso-after-sales.m-hero.com/segments/owners/C_SYN_001' },
                    { owner_id: 'C_SYN_002', name: '周海岚', owner_url: 'https://sso-after-sales.m-hero.com/segments/owners/C_SYN_002' },
                    { owner_id: 'C_SYN_003', name: '陈思源', owner_url: 'https://sso-after-sales.m-hero.com/segments/owners/C_SYN_003' }
                ],
                linked_vehicles: [
                    { vin: 'LDP917SYN00001234', vehicle_url: 'https://sso-after-sales.m-hero.com/segments/vehicles/LDP917SYN00001234' }
                ]
            }],
            total: 1, size: 50, page: 1, theaters: ['华中区']
        })
    })
};
vm.runInNewContext(source, ctx);
(async () => {
    for (let i = 0; i < 12; i += 1) await Promise.resolve();
    assert(tbody.innerHTML.includes('href="https://sso-after-sales.m-hero.com/segments/owners/C_SYN_001" target="_blank" rel="noopener" data-ds-link="off">林致远</a>'));
    assert(tbody.innerHTML.includes('href="https://sso-after-sales.m-hero.com/segments/vehicles/LDP917SYN00001234" target="_blank" rel="noopener" data-ds-link="off">LDP917SYN00001234</a>'));
    assert(tbody.innerHTML.includes('其余 1 项'));
    assert(!tbody.innerHTML.includes('▼') && !tbody.innerHTML.includes('▾'));
    console.log('ok');
})();
""".replace("SOURCE", json.dumps(str(ROOT / "static" / "js" / "groups-list.js")))
        res = subprocess.run([node, "-e", script], cwd=ROOT, check=True, capture_output=True, text=True, timeout=10)
        assert res.stdout.strip() == "ok"


def test_group_assignments_import_order_links_endpoint_and_ui(monkeypatch):
    monkeypatch.setattr(groups_client, "fetch_group_assignments", lambda **kw: _sample_groups_api_payload())
    monkeypatch.setattr(groups_client, "enrich_group_rows_entities", lambda rows, **kw: rows)

    called = {}

    def fake_import(filename, content, *, actor="", actor_role="", timeout=60.0):
        called["filename"] = filename
        called["size"] = len(content)
        called["actor"] = actor
        called["actor_role"] = actor_role
        return {
            "ok": True,
            "result": {
                "rows_imported": 103,
                "groups_newly_linked_vin": 89,
                "groups_vin_updated": 90,
                "owners_newly_linked_group": 83,
                "owners_newly_linked_ewid": 17,
            },
        }

    refresh_calls = []
    monkeypatch.setattr(groups_client, "import_order_group_links_remote", fake_import)
    monkeypatch.setattr(
        stc_app,
        "maybe_refresh_from_groups_export",
        lambda **kw: refresh_calls.append(kw) or True,
    )

    tc = stc_app.app.test_client()

    # 只读角色不可见导入按钮且接口返回 403
    monkeypatch.setattr(stc_app, "_can_edit_group_assignments", lambda: False)
    page_ro = tc.get("/group-assignments")
    assert page_ro.status_code == 200
    html_ro = page_ro.get_data(as_text=True)
    assert "ga-import-open-btn" not in html_ro
    r403 = tc.post(
        "/api/group-assignments/import-order-links",
        data={"file": (io.BytesIO(b"PK\x03\x04dummy"), "orders.xlsx")},
        content_type="multipart/form-data",
    )
    assert r403.status_code == 403

    # 督导/管理员可见导入按钮与弹窗，且不泄露工程术语
    monkeypatch.setattr(stc_app, "_can_edit_group_assignments", lambda: True)
    monkeypatch.setattr(stc_app, "_actor", lambda: "刘超")
    monkeypatch.setattr(stc_app, "_actor_role", lambda: "admin")
    page_ed = tc.get("/group-assignments")
    assert page_ed.status_code == 200
    html_ed = page_ed.get_data(as_text=True)
    assert "导入订单群关联" in html_ed
    assert "ga-import-modal-root" in html_ed
    body_only = html_ed.split("<body>", 1)[1].split("<script", 1)[0]
    for forbidden in ("unionid", "external_userid", "SQLite", "JSON", "▼", "▾"):
        assert forbidden not in body_only

    # 非法后缀返回 400
    r400 = tc.post(
        "/api/group-assignments/import-order-links",
        data={"file": (io.BytesIO(b"hello"), "orders.txt")},
        content_type="multipart/form-data",
    )
    assert r400.status_code == 400

    # 合法 xlsx 上传透传成功并触发本地库刷新
    refresh_calls.clear()
    r200 = tc.post(
        "/api/group-assignments/import-order-links",
        data={"file": (io.BytesIO(b"PK\x03\x04xlsx-bytes"), "orders.xlsx")},
        content_type="multipart/form-data",
    )
    assert r200.status_code == 200
    body = r200.get_json()
    assert body["ok"] is True
    assert body["result"]["groups_newly_linked_vin"] == 89
    assert called == {"filename": "orders.xlsx", "size": 14, "actor": "刘超", "actor_role": "admin"}
    assert refresh_calls == [{"min_interval": 0.0, "async_run": False, "force": True}]

