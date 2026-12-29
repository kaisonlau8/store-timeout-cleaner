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
