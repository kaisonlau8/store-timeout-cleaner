"""全出口统一脱敏测试：仅脱敏 11 位手机号与 18 位身份证号，其余业务数据不做脱敏（全部合成数据）。"""

from __future__ import annotations

import io
import json
import sqlite3
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from openpyxl import load_workbook

import app as stc_app
import groups_client
from national_recipients import NationalRecipientStore
from privacy_mask import mask_id_card, mask_phone, mask_sensitive_text
from score_export import stores_to_csv, stores_to_xlsx
import stc_live
import timeout_algo
from timeout_store import connect as open_timeout_db, replace_context
import weekly_report as wr

SHANGHAI = ZoneInfo("Asia/Shanghai")

SYN_PHONE_1 = "13812345678"
SYN_PHONE_1_MASKED = "138****5678"
SYN_PHONE_2 = "+86 139-8765-4321"
SYN_PHONE_2_MASKED = "139****4321"
SYN_ID_1 = "42010119900101123X"
SYN_ID_1_MASKED = "420101********123X"
SYN_ID_2 = "310104198812120029"
SYN_ID_2_MASKED = "310104********0029"
SYN_VIN = "LDP917SYN00001234"
SYN_OWNER_NAME = "林致远"
SYN_OWNER_ID = "C_SYN_PRIV_01"
SYN_PLATE = "鄂A91788"
SYN_STORE = "武汉猛士光谷用户中心"
SYN_ROOM = "wr_syn_priv_01"
SYN_GROUP_CLEAN = "光谷猛士917车主服务群"
SYN_GROUP_WITH_PHONE = f"林致远 {SYN_PHONE_1} 交付服务群"
SYN_GROUP_WITH_PHONE_MASKED = f"林致远 {SYN_PHONE_1_MASKED} 交付服务群"


def _ts(text: str) -> int:
    return int(datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=SHANGHAI).timestamp())


def _seed_groups_db(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
            CREATE TABLE canonical_stores (code TEXT PRIMARY KEY, name TEXT NOT NULL, region TEXT NOT NULL DEFAULT '');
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
        conn.execute("INSERT INTO canonical_stores VALUES (?, ?, ?)", ("S001", SYN_STORE, "华中区"))
        conn.execute(
            "INSERT INTO owner_profiles(owner_id, customer_name, phone, primary_store_code, primary_store_name, primary_region) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (SYN_OWNER_ID, SYN_OWNER_NAME, SYN_PHONE_1, "S001", SYN_STORE, "华中区"),
        )
        conn.execute(
            "INSERT INTO vehicle_attribution(vin, plate, owner_id, owner_name, aftersales_series, model, target_code) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (SYN_VIN, SYN_PLATE, SYN_OWNER_ID, SYN_OWNER_NAME, "917", "猛士917 增程版", "S001"),
        )
        conn.execute(
            "INSERT INTO group_assignments(room_id, group_name, linked_vins_json, linked_owners_json, series_json) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                SYN_ROOM,
                SYN_GROUP_WITH_PHONE,
                json.dumps([{"vin": SYN_VIN}], ensure_ascii=False),
                json.dumps([SYN_OWNER_ID], ensure_ascii=False),
                json.dumps(["917"], ensure_ascii=False),
            ),
        )
        conn.commit()
    finally:
        conn.close()


def _seed_timeout_db(root: Path) -> Path:
    db_path = root / "timeout.db"
    conn = open_timeout_db(str(db_path))
    try:
        replace_context(
            conn,
            robot_chat_ids=[SYN_ROOM],
            employee_ids=["emp_syn_1"],
            group_rows=[
                {
                    "group_id": SYN_ROOM,
                    "group_name": SYN_GROUP_WITH_PHONE,
                    "store": SYN_STORE,
                    "theater": "华中区",
                    "create_time": "2026-08-01T08:00:00+08:00",
                    "owner_name": f"张顾问 {SYN_PHONE_1}",
                    "member_count": 6,
                },
                {
                    "group_id": "wr_syn_priv_02",
                    "group_name": SYN_GROUP_CLEAN,
                    "store": SYN_STORE,
                    "theater": "华中区",
                    "create_time": "2026-08-02T08:00:00+08:00",
                    "owner_name": "李服务经理",
                    "member_count": 5,
                },
            ],
        )
        conn.execute(
            "INSERT OR REPLACE INTO timeout_rule(rule_id, rule_name, chat_time_out) VALUES (?, ?, ?)",
            ("r30_priv", "30 分钟未回复预警", 30),
        )
        chat_text = (
            f"车主{SYN_OWNER_NAME}车架号{SYN_VIN}车牌{SYN_PLATE}，"
            f"请联系我 {SYN_PHONE_1} 或 {SYN_PHONE_2}，身份证 {SYN_ID_1} / {SYN_ID_2}"
        )
        conn.execute(
            "INSERT INTO timeout_event(msg_id, rule_id, rule_name, room_id, store, theater, created_at, "
            "room_name, content, exclude_reason) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "msg_priv_1",
                "r30_priv",
                "30 分钟未回复预警",
                SYN_ROOM,
                SYN_STORE,
                "华中区",
                "2026-08-05 09:00:00",
                SYN_GROUP_WITH_PHONE,
                chat_text,
                "",
            ),
        )
        conn.commit()
    finally:
        conn.close()

    timeout_algo.open_db(str(root)).close()

    conn = open_timeout_db(str(db_path))
    try:
        conn.execute(
            "INSERT INTO chat_msg(msg_id, room_id, from_id, msgtime, msgtype, content) VALUES (?, ?, ?, ?, ?, ?)",
            (
                "msg_priv_1",
                SYN_ROOM,
                "wm_syn_customer",
                _ts("2026-08-05 09:00:00"),
                "text",
                f"你好我是{SYN_OWNER_NAME}，车架号{SYN_VIN}，电话{SYN_PHONE_1}，身份证{SYN_ID_1}",
            ),
        )
        conn.execute(
            "INSERT INTO chat_msg(msg_id, room_id, from_id, msgtime, msgtype, content) VALUES (?, ?, ?, ?, ?, ?)",
            (
                "msg_priv_2",
                SYN_ROOM,
                "emp_syn_1",
                _ts("2026-08-05 09:05:00"),
                "text",
                f"收到，备用号 {SYN_PHONE_2} 已记录",
            ),
        )
        conn.commit()
    finally:
        conn.close()
    return db_path


def test_privacy_primitives_mask_only_phone_and_id_card():
    assert mask_phone(SYN_PHONE_1) == SYN_PHONE_1_MASKED
    assert mask_phone(SYN_PHONE_2) == SYN_PHONE_2_MASKED
    assert mask_phone(SYN_PHONE_1_MASKED) == SYN_PHONE_1_MASKED
    assert mask_id_card(SYN_ID_1) == SYN_ID_1_MASKED
    assert mask_id_card(SYN_ID_2) == SYN_ID_2_MASKED
    assert mask_id_card(SYN_ID_1_MASKED) == SYN_ID_1_MASKED

    sample = f"客户{SYN_OWNER_NAME} VIN:{SYN_VIN} 车牌{SYN_PLATE} 手机{SYN_PHONE_1} 身份证{SYN_ID_1}"
    masked = mask_sensitive_text(sample)
    assert SYN_PHONE_1 not in masked and SYN_PHONE_1_MASKED in masked
    assert SYN_ID_1 not in masked and SYN_ID_1_MASKED in masked
    assert SYN_VIN in masked and SYN_OWNER_NAME in masked and SYN_PLATE in masked


def test_pages_apis_and_exports_mask_phones_and_id_cards_but_preserve_business_data(tmp_path, monkeypatch):
    sg_db = tmp_path / "store_groups.sqlite3"
    _seed_groups_db(sg_db)
    timeout_db = _seed_timeout_db(tmp_path)

    monkeypatch.setenv("CLEANER_DB_PATH", str(timeout_db))
    monkeypatch.setenv("MHERO_GROUPS_DB_PATH", str(sg_db))
    monkeypatch.delenv("MHERO_GROUPS_DISABLE", raising=False)
    monkeypatch.delenv("MHERO_PUBLIC_BASE_URL", raising=False)

    # 0) lookup_vehicles_owners 脱敏手机号且不脱敏姓名/VIN
    lookup = groups_client.lookup_vehicles_owners(vins=[SYN_VIN], owner_ids=[SYN_OWNER_ID])
    assert lookup["by_owner"][SYN_OWNER_ID]["phone"] == SYN_PHONE_1_MASKED
    assert lookup["by_owner"][SYN_OWNER_ID]["customer_name"] == SYN_OWNER_NAME
    assert lookup["by_vin"][SYN_VIN]["vin"] == SYN_VIN
    assert lookup["by_vin"][SYN_VIN]["owner_name"] == SYN_OWNER_NAME

    client = stc_app.app.test_client()
    gw_headers = {"X-Forwarded-Host": "sso-after-sales.m-hero.com"}

    def _assert_clean_payload(text: str) -> None:
        assert SYN_PHONE_1 not in text
        assert "13987654321" not in text
        assert "139-8765-4321" not in text
        assert SYN_ID_1 not in text
        assert SYN_ID_2 not in text

    # 1) /group/<room_id> 群详情页（群聊超时正文 + 群名 + 关联车主/车辆）
    grp_resp = client.get(f"/group/{SYN_ROOM}?start=2026-08-01&end=2026-08-31", headers=gw_headers)
    assert grp_resp.status_code == 200
    grp_html = grp_resp.get_data(as_text=True)
    _assert_clean_payload(grp_html)
    assert SYN_PHONE_1_MASKED in grp_html
    assert SYN_ID_1_MASKED in grp_html
    assert SYN_VIN in grp_html and SYN_OWNER_NAME in grp_html and SYN_PLATE in grp_html
    assert "已脱敏" not in grp_html and "未脱敏" not in grp_html

    # 2) /api/group/<room_id>/context 本地聊天上下文
    ctx_resp = client.get(
        f"/api/group/{SYN_ROOM}/context",
        query_string={"at": "2026-08-05 09:00:00", "minutes": "30", "msg_id": "msg_priv_1"},
    )
    assert ctx_resp.status_code == 200
    ctx_text = json.dumps(ctx_resp.get_json(), ensure_ascii=False)
    _assert_clean_payload(ctx_text)
    assert SYN_PHONE_1_MASKED in ctx_text and SYN_PHONE_2_MASKED in ctx_text and SYN_ID_1_MASKED in ctx_text
    assert SYN_VIN in ctx_text and SYN_OWNER_NAME in ctx_text

    # 3) /api/timeout/context 与 /api/group/<room_id>/members（SCRM 实时接口）
    monkeypatch.setattr(
        stc_live,
        "chat_context",
        lambda *args, **kwargs: {
            "messages": [
                {
                    "time": "2026-08-05 09:00:00",
                    "sender": f"{SYN_OWNER_NAME}({SYN_PHONE_1})",
                    "role": "customer",
                    "text": f"VIN={SYN_VIN} 手机{SYN_PHONE_1} 证件{SYN_ID_1}",
                    "trigger": True,
                }
            ]
        },
    )
    tc_resp = client.get(
        "/api/timeout/context",
        query_string={"room_id": SYN_ROOM, "at": "2026-08-05 09:00:00", "minutes": "30"},
    )
    assert tc_resp.status_code == 200
    tc_text = json.dumps(tc_resp.get_json(), ensure_ascii=False)
    _assert_clean_payload(tc_text)
    assert SYN_PHONE_1_MASKED in tc_text and SYN_ID_1_MASKED in tc_text and SYN_VIN in tc_text and SYN_OWNER_NAME in tc_text

    monkeypatch.setattr(
        stc_live,
        "group_members",
        lambda *args, **kwargs: [
            {"userid": "wm_1", "name": f"{SYN_OWNER_NAME} {SYN_PHONE_1}", "nick": f"身份证{SYN_ID_1}", "role": "customer"}
        ],
    )
    mem_resp = client.get(f"/api/group/{SYN_ROOM}/members")
    assert mem_resp.status_code == 200
    mem_text = json.dumps(mem_resp.get_json(), ensure_ascii=False)
    _assert_clean_payload(mem_text)
    assert SYN_PHONE_1_MASKED in mem_text and SYN_ID_1_MASKED in mem_text and SYN_OWNER_NAME in mem_text

    # 4) /api/timeout/events 超时事件明细 API
    ev_resp = client.get("/api/timeout/events?start=2026-08-01&end=2026-08-31&status=all")
    assert ev_resp.status_code == 200
    ev_text = json.dumps(ev_resp.get_json(), ensure_ascii=False)
    _assert_clean_payload(ev_text)
    assert SYN_PHONE_1_MASKED in ev_text and SYN_ID_1_MASKED in ev_text and SYN_VIN in ev_text and SYN_OWNER_NAME in ev_text

    # 5) /store/<store_key> 门店拉群与超时明细页
    st_resp = client.get(f"/store/{SYN_STORE}?date_from=2026-08-01&date_to=2026-08-31")
    assert st_resp.status_code == 200
    st_html = st_resp.get_data(as_text=True)
    _assert_clean_payload(st_html)
    assert SYN_PHONE_1_MASKED in st_html and SYN_VIN in st_html and SYN_OWNER_NAME in st_html
    assert "已脱敏" not in st_html

    # 6) /score/store 评分明细页
    sc_resp = client.get(f"/score/store?name={SYN_STORE}&start=2026-08-01&end=2026-08-31")
    assert sc_resp.status_code == 200
    sc_html = sc_resp.get_data(as_text=True)
    _assert_clean_payload(sc_html)
    assert SYN_PHONE_1_MASKED in sc_html and SYN_ID_1_MASKED in sc_html and SYN_VIN in sc_html

    # 7) /group-assignments 客户群归属页（API 透传含敏感文本）
    monkeypatch.setenv("MHERO_GROUPS_URL", "http://127.0.0.1:9016")
    ga_api_payload = {
        "total": 1,
        "page": 1,
        "size": 50,
        "summary": {"groups_total": 1, "groups_assigned": 1, "groups_pending": 0, "groups_non_store": 0},
        "regions": ["华中区"],
        "stores": [{"code": "S001", "name": SYN_STORE, "region": "华中区"}],
        "rows": [
            {
                "room_id": SYN_ROOM,
                "group_name": SYN_GROUP_WITH_PHONE,
                "raw_store": SYN_STORE,
                "owner_name": f"张顾问 {SYN_PHONE_1}",
                "owner_dept": f"华中区 {SYN_ID_1}",
                "member_count": 6,
                "in_robot": 1,
                "status": "assigned",
                "target_code": "S001",
                "target_name": SYN_STORE,
                "target_region": "华中区",
                "linked_vins": [{"vin": SYN_VIN}],
                "linked_owners": [SYN_OWNER_ID],
                "series": ["917"],
                "evidence": {},
            }
        ],
    }

    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda req, timeout=8.0: io.BytesIO(json.dumps(ga_api_payload, ensure_ascii=False).encode("utf-8")),
    )
    ga_resp = client.get("/group-assignments", headers=gw_headers)
    assert ga_resp.status_code == 200
    ga_html = ga_resp.get_data(as_text=True)
    _assert_clean_payload(ga_html)
    assert SYN_GROUP_WITH_PHONE_MASKED in ga_html
    assert SYN_ID_1_MASKED in ga_html
    assert SYN_VIN in ga_html and SYN_OWNER_NAME in ga_html

    # 8) /api/groups/list 与 /api/groups/list/export、/api/groups/keyword/export Excel 导出
    gl_resp = client.get("/api/groups/list", headers=gw_headers)
    assert gl_resp.status_code == 200
    gl_text = json.dumps(gl_resp.get_json(), ensure_ascii=False)
    _assert_clean_payload(gl_text)
    assert SYN_GROUP_WITH_PHONE_MASKED in gl_text and SYN_GROUP_CLEAN in gl_text and SYN_VIN in gl_text

    exp_resp = client.get("/api/groups/list/export")
    assert exp_resp.status_code == 200
    wb = load_workbook(io.BytesIO(exp_resp.data), read_only=True)
    try:
        flat = "\n".join(str(c) for row in wb.active.iter_rows(values_only=True) for c in row if c is not None)
    finally:
        wb.close()
    _assert_clean_payload(flat)
    assert SYN_GROUP_WITH_PHONE_MASKED in flat and SYN_GROUP_CLEAN in flat

    kw_exp = client.get("/api/groups/keyword/export?keyword=服务群")
    assert kw_exp.status_code == 200
    kw_wb = load_workbook(io.BytesIO(kw_exp.data), read_only=True)
    try:
        kw_flat = "\n".join(
            str(c)
            for name in kw_wb.sheetnames
            for row in kw_wb[name].iter_rows(values_only=True)
            for c in row
            if c is not None
        )
    finally:
        kw_wb.close()
    _assert_clean_payload(kw_flat)
    assert SYN_GROUP_WITH_PHONE_MASKED in kw_flat

    # 9) 周报 Excel 与评分 CSV/XLSX 导出脱敏
    report = wr.build_weekly_report(
        "2026-08-03",
        [
            {
                "room_id": SYN_ROOM,
                "group_name": SYN_GROUP_WITH_PHONE,
                "store": SYN_STORE,
                "theater": "华中区",
                "in_robot": 1,
                "create_time": "2026-08-04T10:00:00+08:00",
                "owner_name": f"张顾问 {SYN_ID_1}",
                "member_count": 6,
            }
        ],
        [],
    )
    xlsx_path = wr.write_weekly_excel(report, tmp_path / "weekly_priv.xlsx")
    wbook = load_workbook(xlsx_path, read_only=True)
    try:
        wflat = "\n".join(
            str(c) for row in wbook["本周新建群"].iter_rows(values_only=True) for c in row if c is not None
        )
    finally:
        wbook.close()
    _assert_clean_payload(wflat)
    assert SYN_GROUP_WITH_PHONE_MASKED in wflat and SYN_ID_1_MASKED in wflat

    score_rows = [
        {
            "name": SYN_STORE,
            "code": "S001",
            "theater": "华中区",
            "robot_group_count": 10,
            "raw": 2,
            "valid": 1,
            "llm_excluded": 0,
            "rate": 0.1,
            "rank": 1,
            "tier": "S",
            "score": 95,
            "remark": f"联系人{SYN_OWNER_NAME} 电话{SYN_PHONE_1} 证件{SYN_ID_1} VIN:{SYN_VIN}",
        }
    ]
    csv_text = stores_to_csv(score_rows).decode("utf-8-sig")
    _assert_clean_payload(csv_text)
    assert SYN_PHONE_1_MASKED in csv_text and SYN_ID_1_MASKED in csv_text and SYN_VIN in csv_text and SYN_OWNER_NAME in csv_text
    sx_wb = load_workbook(io.BytesIO(stores_to_xlsx(score_rows)), read_only=True)
    try:
        sx_flat = "\n".join(str(c) for row in sx_wb.active.iter_rows(values_only=True) for c in row if c is not None)
    finally:
        sx_wb.close()
    _assert_clean_payload(sx_flat)
    assert SYN_PHONE_1_MASKED in sx_flat and SYN_ID_1_MASKED in sx_flat and SYN_VIN in sx_flat

    # 10) 全国收件人公开列表脱敏备注且绝不暴露手机号，内部投递仍保留号码
    nr_store = NationalRecipientStore(tmp_path / "nr.json")
    nr_store.upsert(
        {"name": "测试负责人", "phone": SYN_PHONE_1, "note": f"备用 {SYN_PHONE_2} / {SYN_ID_1}"},
        actor="管理员",
    )
    pub_json = json.dumps(nr_store.list_public(), ensure_ascii=False)
    _assert_clean_payload(pub_json)
    assert SYN_PHONE_2_MASKED in pub_json and SYN_ID_1_MASKED in pub_json
    delivery = nr_store.list_delivery()
    assert delivery and delivery[0]["phone"] == SYN_PHONE_1
