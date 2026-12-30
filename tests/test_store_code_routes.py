"""标准化单店路由 /stores/<store_code>、7 系统单店切换栏、全站门店链接统一与全量门店分群同步测试（合成数据）。"""

from __future__ import annotations

import io
import json
import shutil
import sqlite3
import subprocess
from pathlib import Path

from tests.test_coverage_store import _minimal_stats
import app as stc_app
import groups_client
import timeout_algo
from timeout_store import connect as open_timeout_db, replace_context

ROOT = Path(__file__).resolve().parent.parent

STORE_1_CODE = "MSCHUB001"
STORE_1_NAME = "武汉猛士光谷用户中心"
STORE_2_CODE = "MSCHUD002"
STORE_2_NAME = "上海猛士浦东体验中心"
STORE_EMPTY_CODE = "MSCHUB009"
STORE_EMPTY_NAME = "长沙猛士星沙交付中心"
SYN_VIN = "LDP917SYN00009988"
SYN_OWNER_ID = "C_SYN_ST_01"
SYN_OWNER_NAME = "陈思源"
SYN_ROOM_1 = "wr_syn_st_01"
SYN_ROOM_2 = "wr_syn_st_02"


def _write_snapshot(snap_path: Path) -> None:
    payload = {
        "schema_version": 2,
        "stores": [
            {
                "code": STORE_1_CODE,
                "name": STORE_1_NAME,
                "full_name": "武汉猛士光谷汽车销售服务有限公司",
                "region": "华中区",
                "store_type": "直营店",
                "store_func": "用户中心",
                "status": "active",
                "supervisor_name": "张督导",
                "service_manager_names": ["李经理", "王主管"],
                "aliases": ["光谷老店"],
                "legacy_code": "OLDWH01",
                "legacy_name": "武汉光谷老门店",
            },
            {
                "code": STORE_2_CODE,
                "name": STORE_2_NAME,
                "region": "华东区",
                "store_type": "代理店",
                "store_func": "交付服务中心",
                "status": "active",
                "supervisor_name": "周督导",
                "service_manager_names": ["赵经理"],
                "aliases": [],
            },
            {
                "code": STORE_EMPTY_CODE,
                "name": STORE_EMPTY_NAME,
                "region": "华中区",
                "store_type": "直营店",
                "store_func": "交付服务中心",
                "status": "active",
                "supervisor_name": "张督导",
                "service_manager_names": ["孙经理"],
                "aliases": [],
            },
        ],
        "store_mappings": {},
        "group_assignments": {},
        "segments": [
            {
                "slug": "all-active",
                "name": "全部在网门店",
                "entity_type": "store",
                "cohort_mode": "base",
                "store_codes": [STORE_1_CODE, STORE_2_CODE, STORE_EMPTY_CODE],
                "store_count": 3,
            },
            {
                "slug": "direct-stores",
                "name": "直营门店",
                "entity_type": "store",
                "cohort_mode": "builtin",
                "store_codes": [STORE_1_CODE, STORE_EMPTY_CODE],
            },
            {
                "slug": "agency-stores",
                "name": "代理门店",
                "entity_type": "store",
                "cohort_mode": "builtin",
                "store_codes": [STORE_2_CODE],
            },
            {
                "slug": "manual-key-stores",
                "name": "重点督办门店",
                "entity_type": "store",
                "cohort_mode": "manual",
                "store_codes": [STORE_1_CODE],
            },
            {
                "slug": "filter-user-centers",
                "name": "筛选-用户中心",
                "entity_type": "store",
                "cohort_mode": "filter",
                "store_codes": [STORE_1_CODE],
            },
            {
                "slug": "upload-q4-campaign",
                "name": "上传-Q4活动门店",
                "entity_type": "store",
                "cohort_mode": "upload",
                "store_codes": [STORE_2_CODE],
            },
            {
                "slug": "person-vip-ignore",
                "name": "非门店分群不应出现",
                "entity_type": "person",
                "cohort_mode": "builtin",
                "store_codes": [],
            },
        ],
    }
    snap_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _seed_groups_sqlite(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
            CREATE TABLE canonical_stores (
                code TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                region TEXT NOT NULL DEFAULT '',
                store_type TEXT NOT NULL DEFAULT '',
                store_func TEXT NOT NULL DEFAULT '',
                supervisor_name TEXT NOT NULL DEFAULT '',
                service_managers_json TEXT NOT NULL DEFAULT '[]',
                status TEXT NOT NULL DEFAULT 'active'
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
            "INSERT INTO owner_profiles VALUES (?, ?, '', '13800009988', ?, ?, '华中区')",
            (SYN_OWNER_ID, SYN_OWNER_NAME, STORE_1_CODE, STORE_1_NAME),
        )
        conn.execute(
            "INSERT INTO vehicle_attribution(vin, plate, owner_id, owner_name, aftersales_series, model, target_code) "
            "VALUES (?, '鄂A99881', ?, ?, '917', '猛士917', ?)",
            (SYN_VIN, SYN_OWNER_ID, SYN_OWNER_NAME, STORE_1_CODE),
        )
        conn.execute(
            "INSERT INTO group_assignments VALUES (?, '光谷917车主服务群', ?, ?, '[\"917\"]')",
            (SYN_ROOM_1, json.dumps([{"vin": SYN_VIN}]), json.dumps([SYN_OWNER_ID])),
        )
        conn.commit()
    finally:
        conn.close()


def _seed_cleaner_env(tmp_path: Path, monkeypatch):
    snap_path = tmp_path / "store_groups.json"
    _write_snapshot(snap_path)
    sg_db = tmp_path / "store_groups.sqlite3"
    _seed_groups_sqlite(sg_db)

    timeout_db = tmp_path / "timeout.db"
    conn = open_timeout_db(str(timeout_db))
    try:
        replace_context(
            conn,
            robot_chat_ids=[SYN_ROOM_1],
            employee_ids=[],
            group_rows=[
                {
                    "group_id": SYN_ROOM_1,
                    "group_name": "光谷917车主服务群",
                    "store": STORE_1_NAME,
                    "theater": "华中区",
                    "create_time": "2026-08-01T10:00:00+08:00",
                    "owner_name": "李经理",
                    "member_count": 10,
                },
                {
                    "group_id": SYN_ROOM_2,
                    "group_name": "浦东VIP交付服务群",
                    "store": STORE_2_NAME,
                    "theater": "华东区",
                    "create_time": "2026-08-02T10:00:00+08:00",
                    "owner_name": "赵经理",
                    "member_count": 6,
                },
            ],
        )
        conn.execute(
            "INSERT OR REPLACE INTO timeout_rule(rule_id, rule_name, chat_time_out) VALUES ('2055182790919555459', '30 分钟未回复预警', 30)"
        )
        conn.execute(
            "INSERT INTO timeout_event(msg_id, rule_id, rule_name, room_id, store, theater, created_at, room_name, content, exclude_reason) "
            "VALUES ('m_st_1', '2055182790919555459', '30 分钟未回复预警', ?, ?, '华中区', '2026-08-05 10:00:00', '光谷917车主服务群', '预约保养咨询', '')",
            (SYN_ROOM_1, STORE_1_NAME),
        )
        conn.commit()
    finally:
        conn.close()
    timeout_algo.open_db(str(tmp_path)).close()

    data = _minimal_stats()
    data["stats"]["national"]["all"]["store_stats"] = {STORE_1_NAME: 1, STORE_2_NAME: 1}
    data["stats"]["national"]["filter"]["store_stats"] = {STORE_1_NAME: 1}
    data["stats"]["after_may1"]["all"]["store_stats"] = {STORE_1_NAME: 1, STORE_2_NAME: 1}
    data["stats"]["after_may1"]["filter"]["store_stats"] = {STORE_1_NAME: 1}
    data_file = tmp_path / "data.json"
    data_file.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    monkeypatch.setenv("CLEANER_DB_PATH", str(timeout_db))
    monkeypatch.setenv("CLEANER_DATA_FILE", str(data_file))
    monkeypatch.setenv("MHERO_GROUPS_EXPORT_PATH", str(snap_path))
    monkeypatch.setenv("MHERO_GROUPS_DB_PATH", str(sg_db))
    monkeypatch.delenv("MHERO_GROUPS_DISABLE", raising=False)
    monkeypatch.delenv("MHERO_PUBLIC_BASE_URL", raising=False)
    groups_client.reset_cache()
    try:
        from mhero_auth import store_groups as sg_mod

        sg_mod.reset_cache()
    except Exception:
        pass
    return stc_app.app.test_client()


def test_canonical_store_code_route_cross_links_and_empty_states(tmp_path, monkeypatch):
    client = _seed_cleaner_env(tmp_path, monkeypatch)
    gw_headers = {"X-Forwarded-Host": "sso-after-sales.m-hero.com"}

    # 1) /stores/<store_code> 支持小写自动归一大写，渲染 7 系统切换栏、门店类型/功能、督导/售后负责人及人/车直链
    resp = client.get(
        f"/stores/{STORE_1_CODE.lower()}?start=2026-08-01&end=2026-08-31",
        headers=gw_headers,
    )
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert f"<h1>{STORE_1_NAME}</h1>" in html
    assert STORE_1_CODE in html
    assert "直营店" in html and "用户中心" in html
    assert "督导 张督导" in html and "售后负责人 李经理、王主管" in html
    assert "13800009988" not in html
    assert "▼" not in html and "▾" not in html
    assert "ant-page-header-sub" not in html.split("<body>", 1)[1]

    # 校验 7 系统单店切换栏全部存在且公网 URL 绝对路径正确、企业微信高亮
    expected_cross = [
        ("总档案", f"https://sso-after-sales.m-hero.com/segments/stores/{STORE_1_CODE}"),
        ("联络人", f"https://sso-after-sales.m-hero.com/contacts/stores/{STORE_1_CODE}"),
        ("企业微信", f"https://sso-after-sales.m-hero.com/timeout/stores/{STORE_1_CODE}"),
        ("区域报表", f"https://sso-after-sales.m-hero.com/report/stores/{STORE_1_CODE}"),
        ("NSS 回访", f"https://sso-after-sales.m-hero.com/nss/stores/{STORE_1_CODE}"),
        ("事故车", f"https://sso-after-sales.m-hero.com/accident/stores/{STORE_1_CODE}"),
        ("VIP 保养", f"https://sso-after-sales.m-hero.com/vip/stores/{STORE_1_CODE}"),
    ]
    for label, url in expected_cross:
        assert f'href="{url}"' in html, f"missing cross-link {label} -> {url}"
        assert f">{label}</a>" in html
    assert f'class="store-cross-link is-active" href="https://sso-after-sales.m-hero.com/timeout/stores/{STORE_1_CODE}" data-ds-link="off" aria-current="page">企业微信</a>' in html

    # 校验群列表内嵌关联车主/车辆直链
    assert f'href="https://sso-after-sales.m-hero.com/segments/owners/{SYN_OWNER_ID}" target="_blank" rel="noopener" data-ds-link="off">{SYN_OWNER_NAME}</a>' in html
    assert f'href="https://sso-after-sales.m-hero.com/segments/vehicles/{SYN_VIN}" target="_blank" rel="noopener" data-ds-link="off">{SYN_VIN}</a>' in html

    # 本地开发 Host 下 7 系统链接切至本机端口
    local_html = client.get(f"/stores/{STORE_1_CODE}", headers={"Host": "127.0.0.1:5001"}).get_data(as_text=True)
    assert f'href="http://127.0.0.1:9016/stores/{STORE_1_CODE}"' in local_html
    assert f'href="http://127.0.0.1:5001/stores/{STORE_1_CODE}"' in local_html

    # 2) 在网门店在企微暂无客户群 -> HTTP 200 干净空态且保留 7 系统切换栏
    empty_resp = client.get(f"/stores/{STORE_EMPTY_CODE}", headers=gw_headers)
    assert empty_resp.status_code == 200
    empty_html = empty_resp.get_data(as_text=True)
    assert f"<h1>{STORE_EMPTY_NAME}</h1>" in empty_html
    assert "该门店在企业微信暂无客户群" in empty_html
    assert f'href="https://sso-after-sales.m-hero.com/segments/stores/{STORE_EMPTY_CODE}"' in empty_html

    # 3) 未知门店码 -> HTTP 200 干净空态且保留 7 系统切换栏
    unk_resp = client.get("/stores/UNKNOWN999", headers=gw_headers)
    assert unk_resp.status_code == 200
    unk_html = unk_resp.get_data(as_text=True)
    assert "暂无该门店的企业微信记录" in unk_html
    assert 'href="https://sso-after-sales.m-hero.com/segments/stores/UNKNOWN999"' in unk_html

    # 4) 旧路由 /store/<name> 与 /coverage/store 100% 兼容且携带 7 系统切换栏
    legacy_resp = client.get(f"/store/{STORE_1_NAME}?start=2026-08-01&end=2026-08-31", headers=gw_headers)
    assert legacy_resp.status_code == 200
    legacy_html = legacy_resp.get_data(as_text=True)
    assert f"<h1>{STORE_1_NAME}</h1>" in legacy_html
    assert f'href="https://sso-after-sales.m-hero.com/segments/stores/{STORE_1_CODE}"' in legacy_html

    redir = client.get("/coverage/store", query_string={"name": STORE_1_NAME, "theater": "华中区"})
    assert redir.status_code == 302
    assert redir.location.startswith(f"/stores/{STORE_1_CODE}?")


def test_all_pages_link_to_canonical_store_code_and_segments_sync(tmp_path, monkeypatch):
    client = _seed_cleaner_env(tmp_path, monkeypatch)
    gw_headers = {"X-Forwarded-Host": "sso-after-sales.m-hero.com"}

    # 1) / 首页拉群覆盖表链向 /stores/<CODE> 且门店分群下拉框同步全部 entity_type='store' 分群
    home_html = client.get("/").get_data(as_text=True)
    assert f'href="/stores/{STORE_1_CODE}"' in home_html
    assert f'href="/stores/{STORE_2_CODE}"' in home_html
    for seg_slug in ("direct-stores", "agency-stores", "manual-key-stores", "filter-user-centers", "upload-q4-campaign"):
        assert f'value="{seg_slug}"' in home_html
    assert "person-vip-ignore" not in home_html

    # /api/segments 返回全部 store 分群（含手动、筛选、上传、直营/代理）并排除非 store 分群
    segs = client.get("/api/segments").get_json()["segments"]
    slugs = {s["slug"] for s in segs}
    assert {"direct-stores", "agency-stores", "manual-key-stores", "filter-user-centers", "upload-q4-campaign"} <= slugs
    assert "person-vip-ignore" not in slugs

    # 按新分群筛选 / 生效（仅返回命中门店）
    filtered_home = client.get("/?segment=upload-q4-campaign").get_data(as_text=True)
    assert f'href="/stores/{STORE_2_CODE}"' in filtered_home
    assert f'href="/stores/{STORE_1_CODE}"' not in filtered_home

    # 2) /theater/<theater> 门店链接指向 /stores/<CODE> 并保留时间范围
    th_html = client.get("/theater/华中区?start=2026-08-01&end=2026-08-31").get_data(as_text=True)
    assert f'href="/stores/{STORE_1_CODE}?start=2026-08-01&amp;end=2026-08-31&amp;theater=' in th_html

    # 3) /group/<room_id> 门店链接与返回链接指向 /stores/<CODE> 并保留时间范围
    grp_html = client.get(f"/group/{SYN_ROOM_1}?start=2026-08-01&end=2026-08-31").get_data(as_text=True)
    assert f'href="/stores/{STORE_1_CODE}?start=2026-08-01&amp;end=2026-08-31"' in grp_html

    # 4) /score 与 /score/store 门店链接指向 /stores/<CODE> 并保留时间范围
    score_html = client.get("/score?start=2026-08-01&end=2026-08-31").get_data(as_text=True)
    assert f'href="/stores/{STORE_1_CODE}?start=2026-08-01&amp;end=2026-08-31"' in score_html
    assert "direct-stores" in score_html and "upload-q4-campaign" in score_html
    score_detail_html = client.get(f"/score/store?name={STORE_1_NAME}&start=2026-08-01&end=2026-08-31").get_data(as_text=True)
    assert f'href="/stores/{STORE_1_CODE}?start=2026-08-01&amp;end=2026-08-31"' in score_detail_html

    # 5) /api/timeout/chart 与 /api/groups/list 与 /api/groups/keyword 返回标准 store_code
    chart = client.get("/api/timeout/chart?start=2026-08-01&end=2026-08-31").get_json()
    assert chart["stores"] and chart["stores"][0]["store_code"] == STORE_1_CODE

    glist = client.get("/api/groups/list", headers=gw_headers).get_json()
    by_rid = {r["room_id"]: r for r in glist["rows"]}
    assert by_rid[SYN_ROOM_1]["store_code"] == STORE_1_CODE
    assert by_rid[SYN_ROOM_2]["store_code"] == STORE_2_CODE

    kw = client.get("/api/groups/keyword?keyword=服务群").get_json()
    kw_codes = {r["store"]: r["store_code"] for r in kw["by_store"]}
    assert kw_codes[STORE_1_NAME] == STORE_1_CODE
    assert kw_codes[STORE_2_NAME] == STORE_2_CODE

    # 6) /group-assignments 最终归属门店链接指向 /stores/<target_code>
    monkeypatch.setenv("MHERO_GROUPS_URL", "http://127.0.0.1:9016")
    ga_api_payload = {
        "total": 1,
        "page": 1,
        "size": 50,
        "summary": {"groups_total": 1, "groups_assigned": 1, "groups_pending": 0, "groups_non_store": 0},
        "regions": ["华中区"],
        "stores": [{"code": STORE_1_CODE, "name": STORE_1_NAME, "region": "华中区"}],
        "rows": [
            {
                "room_id": SYN_ROOM_1,
                "group_name": "光谷917车主服务群",
                "raw_store": STORE_1_NAME,
                "owner_name": "李经理",
                "owner_dept": "华中区",
                "member_count": 10,
                "in_robot": 1,
                "status": "assigned",
                "target_code": STORE_1_CODE,
                "target_name": STORE_1_NAME,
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
    ga_html = client.get("/group-assignments", headers=gw_headers).get_data(as_text=True)
    assert f'href="/stores/{STORE_1_CODE}"' in ga_html

    # 7) 验证 display.js 与 timeout.js 在存在 store_code 时优先输出 /stores/<CODE>
    node = shutil.which("node")
    if node:
        js_check = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const dispSrc = fs.readFileSync(DISP_PATH, 'utf8');
const dCtx = {
  URLSearchParams,
  window: { location: { search: '?theater=华中区' }, STORE_META: { '武汉猛士光谷用户中心': { code: 'MSCHUB001', theater: '华中区' } } },
  document: { addEventListener() {} }
};
vm.runInNewContext(dispSrc, dCtx);
assert.equal(dCtx.coverageStoreHref('武汉猛士光谷用户中心'), '/stores/MSCHUB001?theater=%E5%8D%8E%E4%B8%AD%E5%8C%BA');
assert.equal(dCtx.coverageStoreHref('无编码旧店'), '/store/%E6%97%A0%E7%BC%96%E7%A0%81%E6%97%A7%E5%BA%97?theater=%E5%8D%8E%E4%B8%AD%E5%8C%BA');

const toSrc = fs.readFileSync(TO_PATH, 'utf8');
const m = toSrc.match(/    function storeHref\(name\) \{[\s\S]*?\n    \}/);
assert(m);
const tCtx = { URLSearchParams, lastQuery: { start: '2026-08-01', end: '2026-08-31', theater: '华中区' } };
vm.runInNewContext(m[0] + '\nvar r1 = storeHref("武汉猛士光谷用户中心", "MSCHUB001");\nvar r2 = storeHref("无编码旧店");', tCtx);
assert.equal(tCtx.r1, '/stores/MSCHUB001?start=2026-08-01&end=2026-08-31&theater=%E5%8D%8E%E4%B8%AD%E5%8C%BA');
assert.equal(tCtx.r2, '/store/%E6%97%A0%E7%BC%96%E7%A0%81%E6%97%A7%E5%BA%97?start=2026-08-01&end=2026-08-31&theater=%E5%8D%8E%E4%B8%AD%E5%8C%BA');
console.log('ok');
""".replace("DISP_PATH", json.dumps(str(ROOT / "static/js/display.js"))).replace(
            "TO_PATH", json.dumps(str(ROOT / "static/js/timeout.js"))
        )
        res = subprocess.run([node, "-e", js_check], cwd=ROOT, check=True, capture_output=True, text=True, timeout=10)
        assert res.stdout.strip() == "ok"
