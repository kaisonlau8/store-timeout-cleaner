"""验证超时统计系统在 MHERO_GROUPS_EXPORT_PATH 更新时自动按最新门店归属刷新 timeout.db 与 data.json。"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

import app as stc_app
import groups_client
import timeout_store


def test_maybe_refresh_from_groups_export_updates_chat_store(tmp_path: Path, monkeypatch):
    db_file = tmp_path / "timeout.db"
    data_file = tmp_path / "data.json"
    conn = timeout_store.connect(str(db_file))
    with conn:
        conn.execute(
            """
            INSERT INTO chat_store(room_id, store, raw_store, theater, group_name, in_robot, create_time, owner_dept)
            VALUES ('wr_new_1', '', '猛士成都新开体验中心', '', '成都新店服务群', 1, '2026-12-28 10:00:00', '猛士成都新开体验中心')
            """
        )
    conn.close()

    g_file = tmp_path / "store_groups.json"
    g_file.write_text(
        json.dumps(
            {
                "version": 1,
                "stores": [
                    {
                        "code": "MSCSCS099",
                        "name": "猛士汽车成都新开用户中心",
                        "region": "西南区",
                        "segments": ["all-active", "region-xinan"],
                    }
                ],
                "store_mappings": {
                    "猛士成都新开体验中心": {
                        "target_code": "MSCSCS099",
                        "target_name": "猛士汽车成都新开用户中心",
                        "target_region": "西南区",
                        "status": "mapped",
                    }
                },
                "group_assignments": {},
                "segments": [],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv("MHERO_GROUPS_EXPORT_PATH", str(g_file))
    monkeypatch.delenv("MHERO_GROUPS_DISABLE", raising=False)
    monkeypatch.setattr(stc_app, "GROUPS_DB_PATH", str(db_file))
    monkeypatch.setattr(stc_app, "DATA_FILE", str(data_file))
    stc_app._GROUPS_WATCH_STATE.update({"checked_at": 0.0, "sig": None, "running": False})
    groups_client.reset_cache()

    assert stc_app.maybe_refresh_from_groups_export(min_interval=0.0, async_run=False) is True
    assert stc_app.maybe_refresh_from_groups_export(min_interval=0.0, async_run=False) is False

    c2 = sqlite3.connect(str(db_file))
    row = c2.execute("SELECT store, theater FROM chat_store WHERE room_id='wr_new_1'").fetchone()
    c2.close()
    assert row == ("猛士汽车成都新开用户中心", "西南区")
    assert data_file.is_file()
    payload = json.loads(data_file.read_text(encoding="utf-8"))
    assert "猛士汽车成都新开用户中心" in payload["stats"]["national"]["filter"]["store_stats"]

    # 更新 store_groups.json 门店改名 -> 再次触发刷新
    time.sleep(0.02)
    g_file.write_text(
        json.dumps(
            {
                "version": 2,
                "stores": [
                    {
                        "code": "MSCSCS099",
                        "name": "猛士汽车成都高新用户中心",
                        "region": "西南区",
                        "segments": ["all-active", "region-xinan"],
                    }
                ],
                "store_mappings": {
                    "猛士成都新开体验中心": {
                        "target_code": "MSCSCS099",
                        "target_name": "猛士汽车成都高新用户中心",
                        "target_region": "西南区",
                        "status": "mapped",
                    }
                },
                "group_assignments": {},
                "segments": [],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    assert stc_app.maybe_refresh_from_groups_export(min_interval=0.0, async_run=False) is True
    c3 = sqlite3.connect(str(db_file))
    row3 = c3.execute("SELECT store, theater FROM chat_store WHERE room_id='wr_new_1'").fetchone()
    c3.close()
    assert row3 == ("猛士汽车成都高新用户中心", "西南区")


def test_first_get_and_internal_push_sync_chat_store_timeout_event_and_data_json(tmp_path: Path, monkeypatch):
    """验证：
    1) 首次 GET 请求即刻同步（不返回陈旧归属）；
    2) group_assignments 改派/改为非门店同步更新 chat_store、timeout_event 与 data.json；
    3) POST /api/internal/groups-refresh 强制校验 MHERO_GROUPS_TOKEN 并在推送时立即同步。
    """
    db_file = tmp_path / "timeout.db"
    data_file = tmp_path / "data.json"
    conn = timeout_store.connect(str(db_file))
    with conn:
        conn.execute(
            """
            INSERT INTO chat_store(room_id, store, raw_store, theater, group_name, in_robot, create_time, owner_dept)
            VALUES ('wr_reassign_1', '猛士汽车旧门店', '猛士汽车旧门店', '华北区', '测试归属群', 1, '2026-12-28 10:00:00', '猛士汽车旧门店')
            """
        )
        conn.execute(
            """
            INSERT INTO timeout_event(msg_id, rule_id, rule_name, room_id, store, theater, created_at, customer_id, source, room_name)
            VALUES ('m1', 'r1', '30 分钟未回复预警', 'wr_reassign_1', '猛士汽车旧门店', '华北区', '2026-12-28 11:00:00', 'wm1', 'algo', '测试归属群')
            """
        )
    conn.close()

    g_file = tmp_path / "store_groups.json"
    def _write_groups(ver: int, *, status: str, code: str = "", name: str = "", region: str = ""):
        time.sleep(0.02)
        g_file.write_text(
            json.dumps(
                {
                    "version": ver,
                    "stores": [
                        {"code": "ST_A", "name": "猛士汽车武汉A店", "region": "华中区", "segments": ["all-active"]},
                        {"code": "ST_B", "name": "猛士汽车上海B店", "region": "华东区", "segments": ["all-active"]},
                    ],
                    "store_mappings": {},
                    "group_assignments": {
                        "wr_reassign_1": {
                            "target_code": code,
                            "target_name": name,
                            "region": region,
                            "status": status,
                            "method": "manual",
                            "raw_store": "猛士汽车旧门店",
                        }
                    },
                    "segments": [],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

    _write_groups(1, status="assigned", code="ST_A", name="猛士汽车武汉A店", region="华中区")

    monkeypatch.setenv("MHERO_GROUPS_EXPORT_PATH", str(g_file))
    monkeypatch.setenv("MHERO_GROUPS_TOKEN", "secret-sync-token")
    monkeypatch.delenv("MHERO_GROUPS_DISABLE", raising=False)
    monkeypatch.setattr(stc_app, "GROUPS_DB_PATH", str(db_file))
    monkeypatch.setattr(stc_app, "DATA_FILE", str(data_file))
    stc_app._GROUPS_WATCH_STATE.update({"checked_at": 0.0, "sig": None, "running": False, "last_result": None})
    groups_client.reset_cache()

    client = stc_app.app.test_client()

    # 1) 首次 GET /api/segments（页面或接口首访）即同步完成，绝不出现首访读脏
    r_get = client.get("/api/segments")
    assert r_get.status_code == 200
    c = sqlite3.connect(str(db_file))
    assert c.execute("SELECT store, theater FROM chat_store WHERE room_id='wr_reassign_1'").fetchone() == ("猛士汽车武汉A店", "华中区")
    assert c.execute("SELECT store, theater FROM timeout_event WHERE msg_id='m1'").fetchone() == ("猛士汽车武汉A店", "华中区")
    c.close()
    assert "猛士汽车武汉A店" in json.loads(data_file.read_text(encoding="utf-8"))["stats"]["national"]["filter"]["store_stats"]

    # 2) 分群系统把客户群从武汉A店改派到上海B店 -> 通过内部推送接口校验鉴权并即时同步
    _write_groups(2, status="assigned", code="ST_B", name="猛士汽车上海B店", region="华东区")
    assert client.post("/api/internal/groups-refresh", json={}).status_code == 403
    assert client.post(
        "/api/internal/groups-refresh",
        json={},
        headers={"Authorization": "Bearer wrong-token"},
    ).status_code == 403

    r_push = client.post(
        "/api/internal/groups-refresh",
        json={"version": 2},
        headers={"Authorization": "Bearer secret-sync-token"},
    )
    assert r_push.status_code == 200
    body = r_push.get_json()
    assert body["ok"] is True and body["refreshed"] is True
    assert body["result"]["chat_updated"] == 1
    assert body["result"]["events_updated"] == 1

    c = sqlite3.connect(str(db_file))
    assert c.execute("SELECT store, theater FROM chat_store WHERE room_id='wr_reassign_1'").fetchone() == ("猛士汽车上海B店", "华东区")
    assert c.execute("SELECT store, theater FROM timeout_event WHERE msg_id='m1'").fetchone() == ("猛士汽车上海B店", "华东区")
    c.close()
    store_stats = json.loads(data_file.read_text(encoding="utf-8"))["stats"]["national"]["filter"]["store_stats"]
    assert "猛士汽车上海B店" in store_stats and "猛士汽车武汉A店" not in store_stats

    # 3) 分群系统把客户群标记为非门店 -> 清空 store/theater，避免继续计入门店统计
    _write_groups(3, status="non_store")
    r_push2 = client.post(
        "/api/internal/groups-refresh",
        json={"version": 3},
        headers={"Authorization": "Bearer secret-sync-token"},
    )
    assert r_push2.status_code == 200 and r_push2.get_json()["refreshed"] is True
    c = sqlite3.connect(str(db_file))
    assert c.execute("SELECT store, theater FROM chat_store WHERE room_id='wr_reassign_1'").fetchone() == ("", "")
    assert c.execute("SELECT store, theater FROM timeout_event WHERE msg_id='m1'").fetchone() == ("", "")
    c.close()
    assert json.loads(data_file.read_text(encoding="utf-8"))["stats"]["national"]["filter"]["store_stats"] == {}


def test_weekly_report_load_inputs_overlays_latest_groups_attribution(tmp_path: Path, monkeypatch):
    """即使周报离线 CLI 单独运行且 DB 尚未刷新，也能实时套用最新 store_groups.json 归属。"""
    import weekly_report

    db_file = tmp_path / "timeout.db"
    metrics_file = tmp_path / "metrics.jsonl"
    metrics_file.write_text("", encoding="utf-8")
    conn = timeout_store.connect(str(db_file))
    with conn:
        conn.execute(
            """
            INSERT INTO chat_store(room_id, store, raw_store, theater, group_name, in_robot, create_time)
            VALUES ('wr_wk_1', '猛士旧店', '猛士旧店', '华北区', '周报测试群', 1, '2026-12-22 10:00:00')
            """
        )
        conn.execute(
            """
            INSERT INTO timeout_rule(rule_id, rule_name, chat_time_out, extra, updated_at)
            VALUES ('r30', '30 分钟未回复预警', 30, '{}', '2026-12-22 00:00:00')
            """
        )
        conn.execute(
            """
            INSERT INTO timeout_event(msg_id, rule_id, rule_name, room_id, store, theater, created_at, customer_id, source, room_name)
            VALUES ('mw1', 'r30', '30 分钟未回复预警', 'wr_wk_1', '猛士旧店', '华北区', '2026-12-22 11:00:00', 'wm1', 'algo', '周报测试群')
            """
        )
    conn.close()

    g_file = tmp_path / "store_groups.json"
    g_file.write_text(
        json.dumps(
            {
                "version": 1,
                "stores": [{"code": "ST_NEW", "name": "猛士汽车广州新店", "region": "华南区"}],
                "store_mappings": {},
                "group_assignments": {
                    "wr_wk_1": {
                        "target_code": "ST_NEW",
                        "target_name": "猛士汽车广州新店",
                        "region": "华南区",
                        "status": "assigned",
                        "method": "manual",
                        "raw_store": "猛士旧店",
                    }
                },
                "segments": [],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv("MHERO_GROUPS_EXPORT_PATH", str(g_file))
    monkeypatch.delenv("MHERO_GROUPS_DISABLE", raising=False)
    groups_client.reset_cache()

    rows, _metrics, events, _summary = weekly_report._load_inputs(str(db_file), None, str(metrics_file), None)
    assert rows[0]["store"] == "猛士汽车广州新店"
    assert rows[0]["theater"] == "华南区"
    assert events[0]["store"] == "猛士汽车广州新店"
    assert events[0]["theater"] == "华南区"
