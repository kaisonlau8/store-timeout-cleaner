"""测试 store-timeout-cleaner 对接 m-hero-groups 门店与用户分群：客户端、区域/分群筛选与存量清洗脚本。"""

from __future__ import annotations

import importlib
import json
import sqlite3
from pathlib import Path

import groups_client
from scripts import clean_stores_and_regions
from timeout_store import connect


def _write_sample_groups_export(path: Path) -> Path:
    payload = {
        "schema_version": 1,
        "source": "m-hero-groups",
        "version": 1,
        "synced_at": "2026-12-28 16:00:00",
        "store_count": 2,
        "regions": ["华中区", "华东区"],
        "stores": [
            {
                "code": "MSCHUB002",
                "name": "猛士汽车武汉光谷用户中心",
                "region": "华中区",
                "city": "武汉市",
                "status": "active",
                "aliases": ["猛士武汉光谷体验中心（T）"],
                "segments": ["all-active", "region-huazhong", "direct-stores"],
            },
            {
                "code": "MSCSHS012",
                "name": "猛士汽车上海浦东零售中心",
                "region": "华东区",
                "city": "上海市",
                "status": "active",
                "aliases": ["猛士上海松江体验中心（T）"],
                "segments": ["all-active", "region-huadong"],
            },
        ],
        "store_mappings": {
            "猛士武汉光谷体验中心（T）": {
                "target_code": "MSCHUB002",
                "target_name": "猛士汽车武汉光谷用户中心",
                "region": "华中区",
                "status": "mapped",
                "source": "district_match",
            },
            "猛士上海松江体验中心（T）": {
                "target_code": "MSCSHS012",
                "target_name": "猛士汽车上海浦东零售中心",
                "region": "华东区",
                "status": "mapped",
                "source": "dms_transition",
            },
            "猛士汽车拉萨体验中心": {
                "target_code": "",
                "target_name": "",
                "region": "",
                "status": "pending",
                "source": "auto_pending",
            },
        },
        "group_assignments": {
            "wr_veh": {
                "target_code": "MSCHUB002",
                "target_name": "猛士汽车武汉光谷用户中心",
                "region": "华中区",
                "status": "assigned",
                "method": "vehicle_attr",
                "raw_store": "猛士上海松江体验中心（T）",
            },
            "wr_map": {
                "target_code": "MSCSHS012",
                "target_name": "猛士汽车上海浦东零售中心",
                "region": "华东区",
                "status": "assigned",
                "method": "store_mapping",
                "raw_store": "猛士上海松江体验中心（T）",
            },
            "wr_pending": {
                "target_code": "",
                "target_name": "",
                "region": "",
                "status": "pending",
                "method": "pending_store_unmapped",
                "raw_store": "猛士汽车拉萨体验中心",
            },
        },
        "segments": [
            {
                "slug": "all-active",
                "name": "全部在网售后门店",
                "category": "system",
                "is_system": True,
                "store_codes": ["MSCHUB002", "MSCSHS012"],
                "store_count": 2,
            },
            {
                "slug": "direct-stores",
                "name": "直营门店",
                "category": "custom",
                "is_system": False,
                "store_codes": ["MSCHUB002"],
                "store_count": 1,
            },
        ],
    }
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def test_groups_client_and_clean_script(tmp_path: Path, monkeypatch):
    exp = _write_sample_groups_export(tmp_path / "store_groups.json")
    monkeypatch.setenv("MHERO_GROUPS_EXPORT_PATH", str(exp))
    groups_client.reset_cache()

    assert groups_client.is_available() is True
    rs = groups_client.resolve_store("猛士上海松江体验中心（T）")
    assert rs and rs["name"] == "猛士汽车上海浦东零售中心" and rs["region"] == "华东区"
    # 车辆归属优先于原始门店名
    assert groups_client.resolve_group("wr_veh", raw_store="猛士上海松江体验中心（T）") == ("猛士汽车武汉光谷用户中心", "华中区")
    assert groups_client.segment_store_names("direct-stores") == {"猛士汽车武汉光谷用户中心"}

    # 准备旧 timeout.db 与 data.json，运行清洗脚本
    db_path = tmp_path / "timeout.db"
    data_path = tmp_path / "data.json"
    backup_dir = tmp_path / ".backups"
    conn = connect(str(db_path))
    try:
        conn.executemany(
            "INSERT INTO chat_store(room_id, store, theater, group_name, in_robot, create_time) VALUES (?, ?, ?, ?, ?, ?)",
            [
                ("wr_veh", "猛士上海松江体验中心（T）", "华东战区", "车主群A", 1, "2026-12-01T10:00:00+08:00"),
                ("wr_map", "猛士上海松江体验中心（T）", "华东战区", "车主群B", 0, "2026-12-02T10:00:00+08:00"),
                ("wr_pending", "猛士汽车拉萨体验中心", "西南战区", "拉萨群", 1, "2026-12-03T10:00:00+08:00"),
            ],
        )
        conn.execute(
            "INSERT INTO timeout_event(msg_id, rule_id, rule_name, room_id, store, theater, created_at, room_name, content) "
            "VALUES ('m1', 'r30', '30分钟', 'wr_veh', '猛士上海松江体验中心（T）', '华东战区', '2026-12-10 10:00:00', '车主群A', '在吗')"
        )
        conn.commit()
    finally:
        conn.close()
    data_path.write_text(json.dumps({"summary": {}}, ensure_ascii=False), encoding="utf-8")

    stats = clean_stores_and_regions.clean_database(
        db_path,
        groups_export=exp,
        data_json_path=data_path,
        backup_dir=backup_dir,
        dry_run=False,
    )
    assert stats["chat_assigned"] == 2
    assert stats["chat_unassigned"] == 1
    assert stats["events_updated"] == 1

    # 检查备份已生成，且 raw_store 被完整保留
    assert list(backup_dir.glob("timeout.db.*.bak"))
    conn2 = sqlite3.connect(str(db_path))
    conn2.row_factory = sqlite3.Row
    try:
        rows = {r["room_id"]: dict(r) for r in conn2.execute("SELECT room_id, store, raw_store, theater FROM chat_store")}
        assert rows["wr_veh"]["store"] == "猛士汽车武汉光谷用户中心"
        assert rows["wr_veh"]["theater"] == "华中区"
        assert rows["wr_veh"]["raw_store"] == "猛士上海松江体验中心（T）"
        assert rows["wr_map"]["store"] == "猛士汽车上海浦东零售中心"
        assert rows["wr_map"]["theater"] == "华东区"
        # 待人工分配群：store/theater 清空但 raw_store 完整留存，绝不强行跨城归店
        assert rows["wr_pending"]["store"] == ""
        assert rows["wr_pending"]["theater"] == ""
        assert rows["wr_pending"]["raw_store"] == "猛士汽车拉萨体验中心"

        ev = conn2.execute("SELECT store, theater FROM timeout_event WHERE msg_id='m1'").fetchone()
        assert ev["store"] == "猛士汽车武汉光谷用户中心"
        assert ev["theater"] == "华中区"
    finally:
        conn2.close()

    # 检查 data.json 与 /api/segments + /region/华中区 路由别名
    rebuilt = json.loads(data_path.read_text(encoding="utf-8"))
    assert "猛士汽车武汉光谷用户中心" in rebuilt["stats"]["national"]["all"]["store_stats"]

    monkeypatch.setenv("CLEANER_DB_PATH", str(db_path))
    monkeypatch.setenv("CLEANER_DATA_FILE", str(data_path))
    monkeypatch.delenv("MHERO_AUTH", raising=False)
    monkeypatch.delenv("MHERO_AUTH_CLEANER", raising=False)
    import app as app_mod

    app_mod = importlib.reload(app_mod)
    tc = app_mod.app.test_client()
    r_segs = tc.get("/api/segments")
    assert r_segs.status_code == 200
    assert any(s["slug"] == "direct-stores" for s in r_segs.get_json()["segments"])

    r_reg = tc.get("/region/华中区?start=2026-12-01&end=2026-12-28")
    assert r_reg.status_code == 200
    assert "猛士汽车武汉光谷用户中心" in r_reg.get_data(as_text=True)

    r_idx = tc.get("/?segment=direct-stores")
    assert r_idx.status_code == 200
    html = r_idx.get_data(as_text=True)
    import re as _re
    m_tbl = _re.search(r'<table class="store-table" data-coverage="national-all".*?</table>', html, _re.S)
    assert m_tbl is not None
    tbl_text = _re.sub(r"<[^>]+>", "", m_tbl.group(0))
    assert "猛士汽车武汉光谷用户中心" in tbl_text
    assert "猛士汽车上海浦东零售中心" not in tbl_text

    r_score = tc.get("/score?start=2026-12-01&end=2026-12-28&segment=direct-stores")
    assert r_score.status_code == 200
    score_html = r_score.get_data(as_text=True)
    assert "分群 直营门店" in score_html
    assert "分群 direct-stores" not in score_html
