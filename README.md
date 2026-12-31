# 企业微信管理

面向猛士售后门店的企业微信客户群覆盖、回复超时统计、门店超时评分与客户群归属管理控制台。后台从企微 SCRM 生产 OpenAPI 自动定时拉取客户群与会话存档，按可配置的统计判定规则自动计算有效超时与评分，并与「猛士联络人（`:9015`）」「门店与用户分群（`:9016`）」「HeroClaw 通知控制台（`:9017`）」实时协同。

> 归属**猛士售后智能管理**平台。总文档地图与系统依赖见 [m-hero](https://github.com/kaisonlau8/m-hero)，SCRM 接口说明见 [scrm-api](https://github.com/kaisonlau8/scrm-api)。

## 控制台入口

| 功能模块 | 本地路径 | 说明 |
|---------|---------|------|
| 拉群覆盖 | `http://127.0.0.1:5001/` | 全国 / 6 大售后区域 / 门店分群客户群覆盖总览与按月对比 |
| 超时提醒 | `http://127.0.0.1:5001/timeout` | 自选 KPI 超时趋势图、动态规则卡与门店明细下钻 |
| 群管理 | `http://127.0.0.1:5001/groups` | 全量客户群目录（支持按筛选全量导出 Excel）与群名关键字统计 |
| 客户群归属 | `http://127.0.0.1:5001/group-assignments` | 原「门店与用户分群」客户群归属已迁入本系统，支持单条/批量指派与订单群关联导入 |
| 超时评分 | `http://127.0.0.1:5001/score` | 门店超时率与分档得分（支持 CSV / Excel 导出与单店明细 `/score/store`） |
| 通知管理 | `http://127.0.0.1:5001/notifications` | 接入 HeroClaw 统一配置飞书通知/待办模板与维护本系统「全国收件人」（仅展示姓名） |
| 统计规则 | `http://127.0.0.1:5001/admin/rules` | 动态增删改/启停超时判定规则（按生效日期版本化管理并自动后台重算） |
| 单店 / 区域 / 群详情 | `/stores/<store_code>` · `/theater/<region>` · `/group/<room_id>` | 一店一路由（含 7 系统单店切换栏）、售后区域汇总页、单群超时与聊天上下文页 |
| 拉群周报 | `http://127.0.0.1:5001/weekly-reports` | 周期客户群覆盖与超时统计 Excel 周报列表与安全下载 |

本服务**不爬取 DMS**，不使用共享 Chromium 会话，前端全面采用后台定时自动同步与实时变更刷新，**无任何手动刷新 / 手动同步 / 全部重算按钮**。

## 快速开始

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # 填入与 scrm-api 相同的生产凭证
python app.py
```

浏览器打开 `http://127.0.0.1:5001`。客户群覆盖与会话存档超时计算均由后台定时任务全自动同步，未单独配置 `.env` 时会回读同级 `scrm-api/.env`。

## 中台协同与数据口径

### 1. 标准门店、6 大售后区域与实体档案穿透

- **6 大售后区域**：全系统统一采用标准 6 大售后区域（`华北区`、`华东区`、`华南区`、`华中区`、`西南区`、`西北区`），替代旧「战区」口径。
- **门店主目录与分群实时同步**：标准门店目录、门店关联映射与门店分群实时同步自 **猛士联络人（`:9015`）** 与 **门店与用户分群（`:9016`）**（自动监听 `store_groups.json` 及 `/api/internal/groups-refresh` 变更推送并热更新本地 `timeout.db` 与 `data.json`）。
- **门店联系人严格只读**：单店页仅只读展示服务督导与售后负责人**姓名**（不展示手机号），所有门店联系人统一前往「猛士联络人（`:9015`）」中台维护，本系统不提供门店联系人编辑页面或写接口。
- **人 / 车 / 店专属档案直链**：客户群列表、客户群归属、单店页与群详情页中关联的车主、车辆与标准门店均可一键直链穿透至「门店与用户分群（`:9016`）」专属档案页（`/owners/<customer_id>`、`/vehicles/<vin>`、`/stores/<store_code>`），单店页顶部同时提供 7 系统单店切换栏。

### 2. 核心集合口径

| 集合 | 口径与来源 |
|------|-----------|
| 全量客户群 | SCRM `GET /openapi/chat/group/list` 定时同步至 `timeout.db` 的 `chat_store` 表 |
| 已拉机器人 | 客户群成员含配置的企业微信超时提醒机器人账号（`SCRM_ROBOT_USERIDS` / `SCRM_ROBOT_USERNAME`） |
| 门店与售后区域 | 优先按「门店与用户分群」权威客户群归属与 110 家标准门店映射归属，统一归入 6 大售后区域 |
| 超时事件 | 后台定时拉取 SCRM 会话存档（`chat_msg`），按 `/admin/rules` 动态配置的统计判定规则自动计算落库（旧 Excel 上传接口已停用） |
| 群管理 | 基于 `timeout.db` 的 `chat_store` 表提供全量群目录分页检索、筛选全量导出 Excel 与群名关键字子串统计（默认关键字 `X700-VIP`） |

## 核心功能说明

### 超时提醒趋势与动态判定规则

- `/timeout` 支持按 6 大售后区域、门店、日/月/季粒度与日期范围筛选；
- 趋势图支持**自选汇总 KPI 指标**（计入 KPI 消息数、有效超时消息数、规则触发次数、触发群数、涉及门店数、已剔除数）与**各统计判定规则曲线**，内置「默认 / 仅 KPI / 全选」快捷预设，单周期自动切换柱状图、多周期展示折线图；
- `/admin/rules` 中新建、编辑（按生效日期保留历史版本）、停用或删除规则后，趋势图指标、规则卡与评分口径自动同步匹配，并由后台自动触发增量重算（页面仅保留规则增删改查，无「全部重算」手动按钮）。

### 门店超时评分

- 打开 `http://127.0.0.1:5001/score`，默认统计区间为本月 1 日至今天（北京时间），日期控件支持本月、上月、本季度、当年 Q1–Q4、近 30 天（允许区间为 2026-01-01 至今天、起止不超过 366 天）；
- 支持按 6 大售后区域、门店分群与门店关键词筛选，以及 CSV / Excel 导出；点击门店或得分可下钻查看单店超时明细（分「计入」与「剔除」两段并支持查看聊天上下文与群成员）。

分档在参与排名的门店之间按超时率从低到高排序（同率并列取较高档）：

| 名次 | 得分 |
|------|------|
| ≤ 参与排名店数的 20% | 100 |
| 20% 以上、≤ 50% | 80 |
| 其余 | 60 |

- 超时率公式：`(有效超时 + 20×μ) / (机器人群数 + 20) × 100`，其中 `μ` 为参与排名门店的有效超时合计 / 机器人群数合计。
- 特殊门店口径：
  - 有客户群但机器人群数为 0：0 分；
  - 徐州泉山、六安金安、杭州西溪、上海闵行四家交付店无独立机器人群时，并入同城零售中心的机器人群数和超时后再排名；
  - 无法匹配在网客户群的门店：取已排名门店平均分。
- 规则过滤与智能复核：先按顺序剔除重复触发、疑似员工/营销话术、寒暄/结束语/纯表情、仅 @ 人及同会话 30 分钟内连发；配置 `DEEPSEEK_API_KEY` 后，系统在后台自动执行增量复核（按正文哈希缓存，不重复调用），复核结果自动计入有效超时并在评分表展示「复核剔除」列；未配置密钥时仅按规则出分。

### 客户群归属（`/group-assignments`）

- 原位于「门店与用户分群」的客户群归属管理已迁入本系统，与中台 `/api/v1/groups*` 实时双向联动并在保存后即时热刷新本地统计库；
- 支持按归属状态（全部 / 已归属 / 待人工分配 / 非门店）、售后区域、归属门店、机器人状态与关键词筛选；
- 支持单条可搜索门店指派、跨页勾选批量指派以及上传 Excel/CSV 导入订单-车架号-客户群关联。

### 通知管理与 HeroClaw 交互卡片（`/notifications`）

- 接入 **HeroClaw 通知控制台（`:9017`）** 统一管理本系统通知与飞书待办规则（周报推送、新增群未配机器人督办、门店超时频发督办）；
- 页面顶部内嵌「全国收件人」管理栏（`/api/national-recipients*`，持久化在本地未入库 JSON），支持从联络人目录按姓名一键添加或按需登记外部人员，界面与通知日志**一律仅展示人员姓名，严禁展示手机号**；
- 经 HeroClaw 下发的所有飞书卡片均附带结构化交互跳转按钮：
  - 单店超时/跟进提醒卡片：**`[查看本店详情]`**（`primary`，`/timeout/stores/<store_code>`）+ **`[查看超时统计]`**（`default`，`/timeout/timeout`）；
  - 区域/汇总周报提醒卡片：**`[查看超时统计]`**（`primary`，`/timeout/timeout`）+ **`[前往企业微信管理]`**（`default`，`/timeout/`）（周报卡片同时附带 `下载明细`）。

### 五级权限、隐私脱敏与悬浮反馈

- **五级角色与数据隔离**（接入全平台统一 `mh_sso` / `mhero_auth`，策略实时生效免重登）：
  - **超级管理员（`admin`）**：全部页面、统计规则、通知管理、全国收件人与客户群归属完整读写；
  - **只读管理员（`readonly_admin`）**：全国全量页面可读（含统计规则与通知管理只读页），隐藏所有写按钮，全部写接口返回 `403`；
  - **督导（`supervisor`）**：全国统计与单店页可读对标；「客户群归属」仅允许在所辖售后区域内写入（指派下拉仅开放本区门店，跨区指派或改派外区群返回 `403`）；隐藏并 `403` 拦截统计规则、通知管理与全国收件人配置；
  - **门店（`store`）**：严格按绑定 `store_codes` 行级过滤全部页面、图表、评分、群列表与导出（访问非绑定门店/群或跨区返回 `403`，未绑定门店展示友好空状态绝不回退全量），零写入；
  - **普通用户（`user`）**：仅开放全国/区域/门店级汇总统计（`/`、`/theater/*`、`/timeout` 汇总图表、`/score` 汇总表），隐藏并 `403` 拦截单个客户群、单店明细、聊天上下文、全量导出、周报与配置路由。
- **统一隐私脱敏**：全系统仅对 11 位中国大陆手机号与 18 位身份证号脱敏，其余业务数据（客户姓名、17 位车架号、车牌、门店与群名等）保持完整展示。
- **固定浮层反馈**：全站通过 `ds/feedback.js` 加载统一 `MheroFeedback` 固定浮层 Toast / Modal（与 `ds/antd-lite.css` `1360px / 24px` 版式对齐），操作提示不挤压页面文档流、不引起滚动条跳动。

## 本地数据文件（默认不提交）

| 路径 | 说明 |
|------|------|
| `data.json` | 最近一次拉群覆盖汇总统计 |
| `timeout.db` | 客户群、会话存档消息、动态判定规则与超时事件库 |
| `data/heroclaw_notify_rules.json` | 本系统通知规则持久化配置 |
| `data/national_recipients.json` | 本系统全国收件人持久化配置 |
| `data/weekly_reports/` | 周期拉群与超时周报 Excel / 简报产物 |

开发调试可用环境变量 `CLEANER_DB_PATH`、`CLEANER_DATA_FILE` 指向本地数据副本，不影响默认路径。

## 周报（默认 dry-run）

周报仅只读本地 `timeout.db` / JSON 快照与分层同步 JSONL，不直接请求 SCRM。`weekly_report.json` 默认 `enabled=false`、`dry_run=true`；手工 CLI 仅在显式传 `--send` 或配置 `dry_run=false` 时才发送。

```bash
python scripts/run_weekly_report.py --week 2026-10-19 --dry-run \
  --chat-store-json /path/to/chat_store_snap.json \
  --metrics-jsonl /path/to/scrm-tier-metrics.jsonl \
  --timeout-summary-json /path/to/week_timeout_summary.json \
  --out /path/to/output

# 默认读取 CLEANER_DB_PATH（未配置为 timeout.db），只读打开上一完整周
python scripts/run_weekly_report.py --dry-run
```

- 产物：`YYYY-MM-DD_weekly.xlsx`、`brief.txt`、`YYYY-MM-DD_brief.txt`（默认输出 `data/weekly_reports/`）。
- 常用配置字段（支持 `--config /path/to/local.json` 覆盖）：
  - `weekday/hour/minute`：默认周一 09:40；避开 00:00、08:30、09:00、09:30、12:00 前后 5 分钟；
  - `metrics_path`：优先读 `STC_METRICS_PATH`，其次配置，再回落 `~/m-hero-run/cron-logs/scrm-tier-metrics.jsonl`；
  - `link_base`：优先读 `MHERO_PUBLIC_BASE_URL`（例如 `https://<your-hostname>`，自动拼接 `/timeout/weekly-reports/<file>`），也兼容 `STC_LINK_BASE`；
  - `state_path`：默认 `data/weekly_reports/state.json`，采用跨进程非阻塞 `fcntl` 锁与原子写入去重；
  - `sending_timeout_seconds`：默认 `21600`（6 小时）。
- `/weekly-reports` 与 `/weekly-reports/<file>` 受 SSO 与角色鉴权保护（仅 `admin` / `readonly_admin` / `supervisor` 可访问，未登录返回 `401`，`store` / `user` 返回 `403`），严格校验日期文件名并禁止路径穿越与符号链接下载。

### 定时调度示意

```python
"cleaner-weekly-report": (["09:40"], [PYTHON, str(CLEANER_ROOT / "scripts/run_weekly_report.py"), "--scheduled"]),
```

## 测试与运行

```bash
PYTHONPATH=/path/to/m-hero/m-hero-1/m-hero-auth pytest -q
```

- 生产服务名：`cleaner-web`（监听 `:5001`，统一网关前缀 `/timeout/`）；
- 黄页本地入口：`http://127.0.0.1:9004`。
