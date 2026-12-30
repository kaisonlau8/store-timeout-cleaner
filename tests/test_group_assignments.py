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
    }

    # 只读态下隐藏编辑列且所有写接口返回 403
    monkeypatch.setattr(stc_app, "_can_edit_group_assignments", lambda: False)
    ro_html = client.get("/group-assignments").get_data(as_text=True)
    assert "单条调整" not in ro_html and "确认批量指派" not in ro_html
    assert client.post("/api/group-assignments/assign", json={"room_id": "wr_demo_001", "target_code": "S001"}).status_code == 403
    assert client.post("/group-assignments/assign", data={"room_id": "wr_demo_001", "target_code": "S001"}).status_code == 403
    assert client.post("/api/group-assignments/batch-assign", json={"room_ids": ["wr_demo_001"], "target_code": "S001"}).status_code == 403
    assert client.post("/group-assignments/batch-assign", data={"room_ids": ["wr_demo_001"], "target_code": "S001"}).status_code == 403
