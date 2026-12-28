"""超时趋势图表：规则匹配（新增/修改/停用/删除）、KPI 口径同步与前端自选 KPI 逻辑。"""

import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

import timeout_algo
from timeout_query import query_chart, query_meta

ROOT = Path(__file__).resolve().parent.parent
RULE_30 = "2055182790919555459"
RULE_10 = "2035988283787413634"


def _seed_db(tmp_path: Path) -> str:
    db = str(tmp_path / "timeout.db")
    conn = timeout_algo.open_db(str(tmp_path), db_path=db)
    try:
        conn.executemany(
            "INSERT INTO timeout_event("
            "msg_id, rule_id, rule_name, room_id, store, theater, created_at, room_name, content, exclude_reason"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                # m1 同时命中 10 分钟（仅展示）与 30 分钟（KPI）
                ("m1", RULE_10, "10 分钟未回复预警", "r1", "甲店", "华东战区", "2026-12-05 10:00:00", "甲店群1", "在吗", ""),
                ("m1", RULE_30, "30 分钟未回复预警", "r1", "甲店", "华东战区", "2026-12-05 10:00:00", "甲店群1", "在吗", "重复触发(同一消息)"),
                # m2 仅命中 10 分钟（仅展示）
                ("m2", RULE_10, "10 分钟未回复预警", "r2", "乙店", "华北战区", "2026-12-06 11:00:00", "乙店群1", "有人吗", ""),
                # m3 被 DeepSeek 剔除
                ("m3", RULE_10, "10 分钟未回复预警", "r2", "乙店", "华北战区", "2026-12-06 12:00:00", "乙店群1", "好的", "LLM复核剔除: 寒暄"),
            ],
        )
        conn.commit()
    finally:
        conn.close()
    (tmp_path / "data.json").write_text(
        json.dumps({"updated_at": "2026-12-28 12:00:00", "summary": {}, "stats": {}}, ensure_ascii=False),
        encoding="utf-8",
    )
    return db


@pytest.fixture
def chart_env(tmp_path, monkeypatch):
    db = _seed_db(tmp_path)
    monkeypatch.setenv("CLEANER_DB_PATH", db)
    monkeypatch.setenv("CLEANER_DATA_FILE", str(tmp_path / "data.json"))
    monkeypatch.setenv("MHERO_AUTH", "off")
    monkeypatch.setenv("MHERO_AUTH_CLEANER", "off")
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    import app as app_module

    monkeypatch.setattr(app_module, "_is_admin", lambda: True)
    monkeypatch.setattr(app_module, "_start_recompute", lambda since: True)
    return app_module.app.test_client(), tmp_path, db


def test_chart_exposes_selectable_kpis_and_matches_rule_kpi_flags(chart_env):
    client, _root, _db = chart_env
    payload = client.get(
        "/api/timeout/chart",
        query_string={"grain": "month", "start": "2026-12-01", "end": "2026-12-28"},
    ).get_json()

    assert payload["labels"] == ["2026-12"]
    by_key = {s["key"]: s for s in payload["series"]}
    assert set(by_key) == {
        "kpi_messages",
        "messages",
        "triggers",
        "rooms",
        "stores",
        "excluded",
        f"rule:{RULE_10}",
        f"rule:{RULE_30}",
    }
    # 汇总 KPI 数据准确
    assert by_key["kpi_messages"]["data"] == [1]  # 仅 m1 命中 KPI 规则 30 分钟
    assert by_key["messages"]["data"] == [2]  # m1 + m2
    assert by_key["triggers"]["data"] == [3]  # m1(10) + m1(30) + m2(10)
    assert by_key["rooms"]["data"] == [2]  # r1 + r2
    assert by_key["stores"]["data"] == [2]  # 甲店 + 乙店
    assert by_key["excluded"]["data"] == [1]  # m3
    assert payload["totals"]["kpi_messages"] == 1
    assert payload["totals"]["messages"] == 2

    # 规则元数据与 KPI 标志准确
    assert by_key[f"rule:{RULE_10}"]["counts_for_kpi"] is False
    assert by_key[f"rule:{RULE_10}"]["data"] == [2]
    assert by_key[f"rule:{RULE_30}"]["counts_for_kpi"] is True
    assert by_key[f"rule:{RULE_30}"]["data"] == [1]
    assert by_key["kpi_messages"]["default_selected"] is True
    assert by_key["messages"]["default_selected"] is True


def test_chart_syncs_with_rule_add_modify_disable_and_delete(chart_env):
    client, root, db = chart_env

    # 1. 新增规则：即使尚无触发记录，也会立即出现在图表 series、rules、totals.rules 中
    created = client.post(
        "/api/admin/rules",
        json={
            "name": "20 分钟未回复提醒",
            "minutes": 20,
            "days": [1, 2, 3, 4, 5, 6, 7],
            "start": "09:00",
            "end": "20:00",
            "effective_from": "2026-12-01",
            "enabled": True,
            "counts_for_kpi": True,
        },
    )
    assert created.status_code == 200
    new_key = created.get_json()["rule_key"]

    after_add = query_chart(str(root), grain="month", start="2026-12-01", end="2026-12-28", db_path=db)
    keys = [s["key"] for s in after_add["series"]]
    assert f"rule:{new_key}" in keys
    new_series = next(s for s in after_add["series"] if s["key"] == f"rule:{new_key}")
    assert new_series["name"] == "20 分钟未回复提醒"
    assert new_series["counts_for_kpi"] is True
    assert new_series["enabled"] is True
    assert new_series["data"] == [0]
    assert any(r["rule_id"] == new_key and r["triggers"] == 0 for r in after_add["totals"]["rules"])

    # 2. 修改规则（改名 + 勾选 KPI）：即使历史事件仍带旧 rule_name，图表/卡片/门店表立即同步新名称与新 KPI 口径
    edited = client.post(
        f"/api/admin/rules/{RULE_10}",
        json={
            "name": "15 分钟快速提醒",
            "minutes": 15,
            "days": [1, 2, 3, 4, 5, 6, 7],
            "start": "09:00",
            "end": "20:00",
            "effective_from": "2026-12-20",
            "enabled": True,
            "counts_for_kpi": True,
        },
    )
    assert edited.status_code == 200
    after_edit = query_chart(str(root), grain="month", start="2026-12-01", end="2026-12-28", db_path=db)
    s10 = next(s for s in after_edit["series"] if s["key"] == f"rule:{RULE_10}")
    assert s10["name"] == "15 分钟快速提醒"
    assert s10["counts_for_kpi"] is True
    # 10 分钟改为 KPI 后，m2 也计入 KPI，kpi_messages 从 1 变为 2
    assert after_edit["totals"]["kpi_messages"] == 2
    s_kpi = next(s for s in after_edit["series"] if s["key"] == "kpi_messages")
    assert s_kpi["data"] == [2]
    t10 = next(r for r in after_edit["totals"]["rules"] if r["rule_id"] == RULE_10)
    assert t10["rule_name"] == "15 分钟快速提醒"
    assert t10["counts_for_kpi"] is True
    store_jia = next(st for st in after_edit["stores"] if st["store"] == "甲店")
    assert store_jia["by_rule"][RULE_10]["rule_name"] == "15 分钟快速提醒"

    # 3. 停用无触发记录的新规则：从图表中自动隐藏
    disabled = client.post(
        f"/api/admin/rules/{new_key}",
        json={
            "name": "20 分钟未回复提醒",
            "minutes": 20,
            "days": [1, 2, 3, 4, 5, 6, 7],
            "start": "09:00",
            "end": "20:00",
            "effective_from": "2026-12-01",
            "enabled": False,
            "counts_for_kpi": True,
        },
    )
    assert disabled.status_code == 200
    after_disable = query_chart(str(root), grain="month", start="2026-12-01", end="2026-12-28", db_path=db)
    assert f"rule:{new_key}" not in [s["key"] for s in after_disable["series"]]

    # 4. 删除规则（删除 RULE_10）：立即从 calc_rule / timeout_rule / timeout_event / 图表移除，
    #    且原 m1 上保留的 RULE_30（原先为重复触发）自动提正为有效主事件
    deleted = client.delete(f"/api/admin/rules/{RULE_10}")
    assert deleted.status_code == 200
    assert deleted.get_json()["deleted"] == RULE_10

    after_del = query_chart(str(root), grain="month", start="2026-12-01", end="2026-12-28", db_path=db)
    assert f"rule:{RULE_10}" not in [s["key"] for s in after_del["series"]]
    assert f"rule:{RULE_30}" in [s["key"] for s in after_del["series"]]
    assert after_del["totals"]["messages"] == 1
    assert after_del["totals"]["kpi_messages"] == 1
    assert after_del["totals"]["triggers"] == 1

    conn = timeout_algo.open_db(str(root), db_path=db)
    try:
        ev30 = conn.execute(
            "SELECT exclude_reason FROM timeout_event WHERE msg_id='m1' AND rule_id=?",
            (RULE_30,),
        ).fetchone()
        assert ev30 is not None and ev30["exclude_reason"] == ""
    finally:
        conn.close()

    # 5. 删除全部剩余规则后重新 open_db，绝不会把默认规则复活
    assert client.delete(f"/api/admin/rules/{RULE_30}").status_code == 200
    assert client.delete(f"/api/admin/rules/{new_key}").status_code == 200
    assert client.delete(f"/api/admin/rules/{new_key}").status_code == 404

    conn = timeout_algo.open_db(str(root), db_path=db)
    try:
        assert timeout_algo.list_rules(conn) == []
    finally:
        conn.close()

    empty_chart = query_chart(str(root), grain="month", start="2026-12-01", end="2026-12-28", db_path=db)
    assert [s for s in empty_chart["series"] if s["kind"] == "rule"] == []
    assert empty_chart["totals"]["messages"] == 0
    assert empty_chart["totals"]["kpi_messages"] == 0
    assert query_meta(str(root), db_path=db)["rules"] == []


def test_delete_rule_requires_admin(tmp_path, monkeypatch):
    db = _seed_db(tmp_path)
    monkeypatch.setenv("CLEANER_DB_PATH", db)
    monkeypatch.setenv("MHERO_AUTH", "off")
    monkeypatch.setenv("MHERO_AUTH_CLEANER", "off")
    import app as app_module

    monkeypatch.setattr(app_module, "_is_admin", lambda: False)
    resp = app_module.app.test_client().delete(f"/api/admin/rules/{RULE_10}")
    assert resp.status_code == 403


def test_timeout_js_chart_logic_in_node():
    if not shutil.which("node"):
        pytest.skip("node not installed")
    js_path = ROOT / "static/js/timeout.js"
    script = f"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert/strict');
const src = fs.readFileSync({json.dumps(str(js_path))}, 'utf8');
const ctx = {{ window: {{}}, globalThis: {{}} }};
ctx.window = ctx;
ctx.globalThis = ctx;
vm.runInNewContext(src, ctx);
const L = ctx.TimeoutChartLogic;
assert(L, 'TimeoutChartLogic must be exported');
const arr = (x) => Array.from(x);

const baseSeries = [
  {{ key: 'kpi_messages', name: '计入 KPI 消息数', kind: 'summary', unit: '条', counts_for_kpi: true, default_selected: true, data: [1223] }},
  {{ key: 'messages', name: '有效超时消息数', kind: 'summary', unit: '条', counts_for_kpi: null, default_selected: true, data: [2262] }},
  {{ key: 'rooms', name: '触发群数', kind: 'summary', unit: '个', counts_for_kpi: null, default_selected: false, data: [1063] }},
  {{ key: 'rule:r10', name: '10 分钟未回复预警', kind: 'rule', unit: '次', rule_id: 'r10', enabled: true, counts_for_kpi: false, default_selected: true, data: [2262] }},
  {{ key: 'rule:r30', name: '30 分钟未回复预警', kind: 'rule', unit: '次', rule_id: 'r30', enabled: true, counts_for_kpi: true, default_selected: true, data: [1223] }},
];

// 1. 单周期自动柱状图，多周期折线图
const single = L.buildChartSpec({{ labels: ['2026-12'], series: baseSeries }}, ['kpi_messages', 'rule:r10', 'rule:r30']);
assert.equal(single.chartType, 'bar');
assert.equal(single.isSinglePoint, true);
assert.equal(single.datasets.length, 3);
assert.equal(single.datasets[1].label, '10 分钟未回复预警（仅展示）');
assert.equal(single.datasets[2].label, '30 分钟未回复预警');

const multi = L.buildChartSpec({{ labels: ['2026-11', '2026-12'], series: baseSeries }}, ['kpi_messages', 'rule:r30']);
assert.equal(multi.chartType, 'line');
assert.deepEqual(arr(multi.datasets[0].borderDash), []);
assert.deepEqual(arr(multi.datasets[1].borderDash), [8, 4]);

// 2. 仅 KPI 预设随规则 KPI 开关动态变化
const kpi1 = L.reconcileSelection(baseSeries, {{ preset: 'kpi' }});
assert.deepEqual(arr(kpi1.selected), ['kpi_messages', 'rule:r30']);
const toggledSeries = baseSeries.map(s => s.key === 'rule:r10' ? Object.assign({{}}, s, {{ counts_for_kpi: true }}) : s);
const kpi2 = L.reconcileSelection(toggledSeries, kpi1);
assert.deepEqual(arr(kpi2.selected), ['kpi_messages', 'rule:r10', 'rule:r30']);

// 3. 用户自选后：新增规则自动纳入、删除规则自动剔除、全删回退默认
const custom = {{ preset: 'custom', selected: ['rooms', 'rule:r30'], knownRules: ['r10', 'r30'] }};
const withNew = baseSeries.concat([
  {{ key: 'rule:r15', name: '15 分钟提醒', kind: 'rule', unit: '次', rule_id: 'r15', enabled: true, counts_for_kpi: true, default_selected: true, data: [50] }}
]);
const afterAdd = L.reconcileSelection(withNew, custom);
assert.deepEqual(arr(afterAdd.selected), ['rooms', 'rule:r30', 'rule:r15']);
assert.deepEqual(arr(afterAdd.knownRules), ['r10', 'r30', 'r15']);

const withoutR30 = withNew.filter(s => s.key !== 'rule:r30');
const afterDel = L.reconcileSelection(withoutR30, afterAdd);
assert.deepEqual(arr(afterDel.selected), ['rooms', 'rule:r15']);

// 仅选了被删规则时，自动回退到默认选中，不出现空白故障
const onlyDeleted = L.reconcileSelection(withoutR30, {{ preset: 'custom', selected: ['rule:r30'], knownRules: ['r10', 'r30', 'r15'] }});
assert.equal(onlyDeleted.preset, 'default');
assert(onlyDeleted.selected.length > 0);

// 用户在页面内主动取消勾选全部时（allowEmpty: true），保持空选并提示
const manualEmpty = L.reconcileSelection(baseSeries, {{ preset: 'custom', selected: [], knownRules: ['r10', 'r30'] }}, {{ allowEmpty: true }});
assert.deepEqual(arr(manualEmpty.selected), []);

// 4. 所有规则均非 KPI 时，仅 KPI 预设返回空（触发清晰提示）
const noKpi = baseSeries.map(s => s.kind === 'rule' ? Object.assign({{}}, s, {{ counts_for_kpi: false }}) : s);
assert.deepEqual(arr(L.presetKeys(noKpi, 'kpi')), []);

console.log('chart logic ok');
"""
    res = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
    assert "chart logic ok" in res.stdout
