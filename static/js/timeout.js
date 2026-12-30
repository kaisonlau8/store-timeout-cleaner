(function (global) {
    'use strict';

    const PREF_STORAGE_KEY = 'stc_timeout_chart_prefs_v1';
    const RULES_SYNC_KEY = 'stc_rules_updated_at';

    function presetKeys(seriesList, preset) {
        const list = Array.isArray(seriesList) ? seriesList : [];
        if (preset === 'all') {
            return list.map((s) => s.key);
        }
        if (preset === 'kpi') {
            const kpiRules = list.filter((s) => s.kind === 'rule' && s.counts_for_kpi === true);
            if (!kpiRules.length) return [];
            const keys = [];
            list.forEach((s) => {
                if (s.key === 'kpi_messages' || (s.kind === 'rule' && s.counts_for_kpi === true)) {
                    keys.push(s.key);
                }
            });
            return keys;
        }
        const defaults = list.filter((s) => s.default_selected !== false).map((s) => s.key);
        if (defaults.length) return defaults;
        return list.length ? [list[0].key] : [];
    }

    function sameKeySet(a, b) {
        if (!Array.isArray(a) || !Array.isArray(b)) return false;
        const sa = Array.from(new Set(a)).sort();
        const sb = Array.from(new Set(b)).sort();
        if (sa.length !== sb.length) return false;
        return sa.every((v, idx) => v === sb[idx]);
    }

    function detectPreset(seriesList, selected, preferredPreset) {
        const order = preferredPreset && ['default', 'kpi', 'all'].includes(preferredPreset)
            ? [preferredPreset, 'default', 'kpi', 'all']
            : ['default', 'kpi', 'all'];
        const seen = new Set();
        for (let i = 0; i < order.length; i += 1) {
            const name = order[i];
            if (seen.has(name)) continue;
            seen.add(name);
            if (sameKeySet(selected, presetKeys(seriesList, name))) return name;
        }
        return 'custom';
    }

    function reconcileSelection(seriesList, prefs, options) {
        const list = Array.isArray(seriesList) ? seriesList : [];
        const validKeys = new Set(list.map((s) => s.key));
        const ruleSeries = list.filter((s) => s.kind === 'rule');
        const currentRuleIds = ruleSeries.map((s) => s.rule_id).filter(Boolean);
        const allowEmpty = Boolean(options && options.allowEmpty);
        const ruleFilter = Boolean(options && options.ruleFilter);
        const preset = prefs && typeof prefs.preset === 'string' ? prefs.preset : 'default';

        if (preset === 'default' || preset === 'kpi' || preset === 'all') {
            return {
                preset,
                selected: presetKeys(list, preset),
                knownRules: currentRuleIds,
            };
        }

        const rawSelected = Array.isArray(prefs && prefs.selected) ? prefs.selected : [];
        const kept = [];
        rawSelected.forEach((key) => {
            if (validKeys.has(key) && !kept.includes(key)) kept.push(key);
        });

        if (!ruleFilter) {
            const known = new Set(Array.isArray(prefs && prefs.knownRules) ? prefs.knownRules : []);
            ruleSeries.forEach((s) => {
                if (s.enabled !== false && s.rule_id && !known.has(s.rule_id) && !kept.includes(s.key)) {
                    kept.push(s.key);
                }
            });
        }

        if (!kept.length && !allowEmpty) {
            return {
                preset: 'default',
                selected: presetKeys(list, 'default'),
                knownRules: currentRuleIds,
            };
        }

        return {
            preset: 'custom',
            selected: kept,
            knownRules: currentRuleIds,
        };
    }

    function alphaColor(color, alpha) {
        const raw = String(color || '').trim();
        const hex = raw.match(/^#([0-9a-f]{3}|[0-9a-f]{6})$/i);
        if (hex) {
            let h = hex[1];
            if (h.length === 3) h = h[0] + h[0] + h[1] + h[1] + h[2] + h[2];
            const r = parseInt(h.slice(0, 2), 16);
            const g = parseInt(h.slice(2, 4), 16);
            const b = parseInt(h.slice(4, 6), 16);
            return 'rgba(' + r + ', ' + g + ', ' + b + ', ' + alpha + ')';
        }
        const rgb = raw.match(/^rgba?\((\d+)[,\s]+(\d+)[,\s]+(\d+)/i);
        if (rgb) {
            return 'rgba(' + rgb[1] + ', ' + rgb[2] + ', ' + rgb[3] + ', ' + alpha + ')';
        }
        return raw || 'rgba(21, 93, 252, ' + alpha + ')';
    }

    function seriesLegendLabel(series) {
        let label = series.name || series.key || '';
        if (series.kind === 'rule') {
            if (series.enabled === false) label += '（已停用）';
            else if (series.counts_for_kpi === false) label += '（仅展示）';
        }
        return label;
    }

    function buildChartSpec(data, selectedKeys, palette) {
        const labels = Array.isArray(data && data.labels) ? data.labels : [];
        const allSeries = Array.isArray(data && data.series) ? data.series : [];
        const selectedSet = new Set(Array.isArray(selectedKeys) ? selectedKeys : []);
        const summaryColors = (palette && palette.summary) || {};
        const rulePalette = (palette && palette.rules) || ['#00bba7', '#c27aff', '#fdc700', '#9ae600', '#fb64b6', '#7c86ff', '#00bcff', '#155dfc'];
        const isSinglePoint = labels.length <= 1;
        const chartType = isSinglePoint ? 'bar' : 'line';

        let ruleIndex = 0;
        const colorByKey = {};
        allSeries.forEach((series) => {
            if (series.kind === 'rule') {
                colorByKey[series.key] = rulePalette[ruleIndex % rulePalette.length];
                ruleIndex += 1;
            } else {
                colorByKey[series.key] = summaryColors[series.key] || rulePalette[0];
            }
        });

        const activeSeries = allSeries.filter((s) => selectedSet.has(s.key));
        const datasets = activeSeries.map((series) => {
            const color = colorByKey[series.key];
            const isSummary = series.kind !== 'rule';
            const isDisplayOnly = series.kind === 'rule' && series.counts_for_kpi === false;
            if (isSinglePoint) {
                return {
                    label: seriesLegendLabel(series),
                    data: series.data || [],
                    backgroundColor: isDisplayOnly ? alphaColor(color, 0.28) : alphaColor(color, 0.85),
                    hoverBackgroundColor: color,
                    borderColor: color,
                    borderWidth: isDisplayOnly ? 2 : 1,
                    borderRadius: 6,
                    maxBarThickness: 56,
                    barPercentage: 0.76,
                    categoryPercentage: 0.68,
                    _metricKey: series.key,
                    _unit: series.unit || '',
                };
            }
            return {
                label: seriesLegendLabel(series),
                data: series.data || [],
                borderColor: color,
                backgroundColor: color,
                borderDash: isSummary ? [] : (isDisplayOnly ? [4, 4] : [8, 4]),
                borderWidth: isSummary ? 2.5 : 2,
                tension: 0.25,
                pointRadius: labels.length > 40 ? 0 : 3,
                pointHoverRadius: 5,
                fill: false,
                _metricKey: series.key,
                _unit: series.unit || '',
            };
        });

        return { chartType, isSinglePoint, labels, datasets, colorByKey, activeSeries };
    }

    global.TimeoutChartLogic = {
        PREF_STORAGE_KEY,
        RULES_SYNC_KEY,
        presetKeys,
        detectPreset,
        reconcileSelection,
        alphaColor,
        seriesLegendLabel,
        buildChartSpec,
    };

    if (typeof document === 'undefined') return;

    document.addEventListener('DOMContentLoaded', () => {
        const theme = getComputedStyle(document.documentElement);
        const colorToken = (name) => theme.getPropertyValue(`--color-${name}`).trim();
        const SUMMARY_COLORS = {
            kpi_messages: colorToken('chart-6-active') || '#155dfc',
            messages: colorToken('chart-4') || '#00bcff',
            triggers: colorToken('chart-9') || '#7c86ff',
            rooms: colorToken('chart-7') || '#00d492',
            stores: colorToken('chart-8') || '#fdc700',
            excluded: colorToken('chart-3') || '#fb64b6',
        };
        const RULE_PALETTE = [
            'chart-1-active',
            'chart-5',
            'chart-8',
            'chart-2',
            'chart-3',
            'chart-9',
            'chart-4',
            'chart-6-active',
        ].map(colorToken).filter(Boolean);
        const PALETTE_CONFIG = {
            summary: SUMMARY_COLORS,
            rules: RULE_PALETTE.length ? RULE_PALETTE : ['#00bba7', '#c27aff', '#fdc700', '#fb64b6'],
        };

        let chart;
        let meta = { theaters: [], stores: [], rules: [] };
        let lastData = null;
        const RULE_ID = (new URLSearchParams(location.search).get('rule_id') || '').trim();

        const theaterSel = document.getElementById('theater-select');
        const storeInput = document.getElementById('store-input');
        const storeList = document.getElementById('store-list');
        const startDate = document.getElementById('start-date');
        const endDate = document.getElementById('end-date');
        const filterBtn = document.getElementById('filter-btn');
        const exportLink = document.getElementById('export-link');
        const resultsEl = document.getElementById('timeout-results');
        const canDetails = !resultsEl || resultsEl.dataset.canDetails !== '0';
        const chartHintEl = document.getElementById('chart-hint') || document.querySelector('.chart-hint');
        const chartPickerEl = document.getElementById('chart-kpi-picker');
        const chartPresetsEl = document.getElementById('chart-presets');
        const chartEmptyEl = document.getElementById('chart-empty');

        function loadPrefs() {
            if (RULE_ID) return { preset: 'default', selected: [], knownRules: [] };
            try {
                const raw = localStorage.getItem(PREF_STORAGE_KEY);
                if (!raw) return { preset: 'default', selected: [], knownRules: [] };
                const parsed = JSON.parse(raw);
                if (parsed && typeof parsed === 'object') return parsed;
            } catch (e) {
                // ignore storage failures
            }
            return { preset: 'default', selected: [], knownRules: [] };
        }

        function savePrefs(prefs) {
            if (RULE_ID) return;
            try {
                localStorage.setItem(PREF_STORAGE_KEY, JSON.stringify(prefs));
            } catch (e) {
                // ignore storage failures
            }
        }

        let chartPrefs = loadPrefs();

        function localISODate() {
            const d = new Date();
            const m = String(d.getMonth() + 1).padStart(2, '0');
            const day = String(d.getDate()).padStart(2, '0');
            return d.getFullYear() + '-' + m + '-' + day;
        }

        function fillTheaters() {
            theaterSel.innerHTML = '';
            const opt0 = document.createElement('option');
            opt0.value = '';
            opt0.textContent = '全国 / 全部售后区域';
            theaterSel.appendChild(opt0);
            (meta.theaters || []).forEach((name) => {
                const opt = document.createElement('option');
                opt.value = name;
                opt.textContent = name;
                theaterSel.appendChild(opt);
            });
        }

        function fillStores() {
            const theater = theaterSel.value;
            const stores = (meta.stores || []).filter((row) => !theater || row.theater === theater);
            storeList.innerHTML = '';
            stores.forEach((row) => {
                const opt = document.createElement('option');
                opt.value = row.name;
                storeList.appendChild(opt);
            });
        }

        function readUrl() {
            const params = new URLSearchParams(location.search);
            let q = params.get('q') || '';
            let theater = params.get('theater') || '';
            if (!q && params.get('scope') === 'store') q = params.get('id') || '';
            if (!theater && params.get('scope') === 'theater') theater = params.get('id') || '';
            return {
                theater: theater,
                q: q,
                grain: params.get('grain') || '',
                start: params.get('start') || '',
                end: params.get('end') || '',
                rule_id: RULE_ID || params.get('rule_id') || '',
            };
        }

        function ensureOption(select, value) {
            if (!value) return;
            const exists = Array.prototype.some.call(select.options, (opt) => opt.value === value);
            if (!exists) {
                const opt = document.createElement('option');
                opt.value = value;
                opt.textContent = value;
                select.appendChild(opt);
            }
            select.value = value;
        }

        function applyGrain(grain) {
            const value = grain || 'month';
            document.querySelectorAll('.grain-pills input').forEach((input) => {
                const on = input.value === value;
                input.checked = on;
                const pill = input.closest('.toggle-btn');
                if (pill) pill.classList.toggle('active', on);
            });
        }

        function selectedGrain() {
            const checked = document.querySelector('input[name=grain]:checked');
            return checked ? checked.value : 'month';
        }

        function currentQuery() {
            const q = (storeInput.value || '').trim();
            const theater = theaterSel.value;
            const exact = q && (meta.stores || []).some((row) => row.name === q);
            let scope = 'national';
            let id = '';
            if (exact) {
                scope = 'store';
                id = q;
            } else if (theater && !q) {
                scope = 'theater';
                id = theater;
            }
            return {
                scope,
                id,
                theater,
                q,
                grain: selectedGrain(),
                start: startDate.value,
                end: endDate.value,
                rule_id: RULE_ID || '',
            };
        }

        function queryString(q) {
            const params = new URLSearchParams();
            ['scope', 'id', 'theater', 'q', 'grain', 'start', 'end', 'rule_id'].forEach((key) => {
                if (q[key]) params.set(key, q[key]);
            });
            return params.toString();
        }

        function writeUrl(q) {
            const params = new URLSearchParams(location.search);
            function put(key, value) {
                if (value) params.set(key, value);
                else params.delete(key);
            }
            put('theater', q.theater);
            put('q', q.q);
            put('grain', q.grain);
            put('start', q.start);
            put('end', q.end);
            put('rule_id', q.rule_id);
            if (q.scope && q.scope !== 'national') {
                put('scope', q.scope);
                put('id', q.id);
            } else {
                put('scope', '');
                put('id', '');
            }
            const qs = params.toString();
            history.replaceState(null, '', location.pathname + (qs ? '?' + qs : ''));
        }

        function isRuleDisplayOnly(rule) {
            if (rule && rule.counts_for_kpi !== undefined) {
                return rule.counts_for_kpi === false;
            }
            return Boolean(window.stcKpiTag && window.stcKpiTag(rule && rule.rule_name));
        }

        function ruleHeaderBadges(rule) {
            let html = '';
            if (rule && rule.counts_for_kpi === false) {
                html += ' <span class="ant-tag ant-tag-warning kpi-off" title="该规则只在超时机器人中展示，不计入 KPI/评分">仅展示，不计 KPI</span>';
            } else if (rule && rule.counts_for_kpi === undefined && window.stcKpiTag) {
                html += window.stcKpiTag(rule.rule_name);
            }
            if (rule && rule.enabled === false) {
                html += ' <span class="ant-tag">已停用</span>';
            }
            return html;
        }

        function renderCards(data) {
            const totals = data.totals || {};
            const nowrap = (text) => '<span class="ds-nowrap">' + escapeHtml(text) + '</span>';
            document.getElementById('total-cards').innerHTML =
                cardHtml('计入 KPI 消息', totals.kpi_messages || 0, '计入 KPI 规则的去重消息（统计规则可配）') +
                cardHtml('计入超时的消息', totals.messages || 0, canDetails ? ('去重后的客户消息 · ' + nowrap('点击看明细')) : '去重后的客户消息', canDetails ? {} : null, '', true) +
                cardHtml('规则触发次数', totals.triggers || 0, '各规则合计，一条消息可计多次', canDetails ? {} : null) +
                cardHtml('触发群数', totals.rooms || 0, '有超时计入的客户群') +
                cardHtml('涉及门店', totals.stores || 0, '当前筛选范围内') +
                cardHtml('已剔除', totals.excluded || 0, '规则过滤 + 智能复核（' + nowrap('其中复核剔除 ' + (totals.llm_excluded || 0)) + '）', canDetails ? { status: 'excluded' } : null, '', true);

            const ruleCards = document.getElementById('rule-cards');
            const rules = totals.rules || [];
            if (!rules.length) {
                ruleCards.innerHTML = '';
                return;
            }
            ruleCards.innerHTML = rules.map((rule) => {
                const displayOnly = isRuleDisplayOnly(rule);
                const parts = [];
                if (rule.enabled === false) parts.push(nowrap('已停用'));
                if (displayOnly) parts.push(nowrap('仅展示，不计 KPI'));
                parts.push(nowrap('消息 ' + (rule.messages || 0)));
                parts.push(nowrap('群 ' + (rule.rooms || 0)));
                if (canDetails) parts.push(nowrap('点击看明细'));
                return cardHtml(
                    rule.rule_name || '未命名规则',
                    rule.triggers || 0,
                    parts.join(' · '),
                    canDetails ? { rule_id: rule.rule_id } : null,
                    displayOnly ? '' : '规则触发统计（同一消息先命中 10 分钟规则时记为重复触发），评分口径见超时评分',
                    true
                );
            }).join('');
        }

        let lastQuery = {};
        function evParams(extra) {
            const q = lastQuery;
            return Object.assign({ theater: q.theater || '', q: q.scope === 'store' ? '' : (q.q || ''), store: q.scope === 'store' ? q.id : '', start: q.start || '', end: q.end || '', rule_id: q.rule_id || '' }, extra || {});
        }
        function evAttr(extra, title) {
            return ' data-sd-events="' + escapeHtml(JSON.stringify(evParams(extra))) + '" data-sd-title="' + escapeHtml(title) + '"';
        }
        function cardHtml(title, value, hint, extra, note, rawHint) {
            const click = extra ? ' sd-clickable" role="button" tabindex="0"' + evAttr(extra, title + ' · 明细') + ' title="点击查看明细' : '';
            const noteAttr = note ? ' title="' + escapeHtml(note) + '"' : '';
            const noteIcon = note
                ? '<span class="rule-card-info" role="img" title="' + escapeHtml(note) + '" aria-label="' + escapeHtml(note) + '"><svg class="ai" aria-hidden="true"><use href="#i-info-circle"/></svg></span>'
                : '';
            return (
                '<div class="card' + click + '">' +
                    '<h4' + noteAttr + '>' + escapeHtml(title) + noteIcon + '</h4>' +
                    '<div class="big-number" style="font-size:32px">' + value + '</div>' +
                    '<div class="sub-stat ds-text-pretty">' + (rawHint ? hint : escapeHtml(hint)) + '</div>' +
                '</div>'
            );
        }

        function escapeHtml(text) {
            return String(text)
                .replace(/&/g, '&amp;')
                .replace(/</g, '&lt;')
                .replace(/>/g, '&gt;')
                .replace(/"/g, '&quot;');
        }

        function seriesPeriodTotal(series, totals) {
            if (totals) {
                if (series.key === 'kpi_messages') return totals.kpi_messages || 0;
                if (series.key === 'messages') return totals.messages || 0;
                if (series.key === 'triggers') return totals.triggers || 0;
                if (series.key === 'rooms') return totals.rooms || 0;
                if (series.key === 'stores') return totals.stores || 0;
                if (series.key === 'excluded') return totals.excluded || 0;
            }
            return (series.data || []).reduce((acc, n) => acc + (Number(n) || 0), 0);
        }

        function renderChartPicker(data, spec) {
            if (!chartPickerEl) return;
            const allSeries = Array.isArray(data && data.series) ? data.series : [];
            const selectedSet = new Set(chartPrefs.selected || []);
            const summarySeries = allSeries.filter((s) => s.kind !== 'rule');
            const ruleSeries = allSeries.filter((s) => s.kind === 'rule');

            function chipHtml(series) {
                const active = selectedSet.has(series.key);
                const color = spec.colorByKey[series.key] || '#155dfc';
                const isRule = series.kind === 'rule';
                const isDisplayOnly = isRule && series.counts_for_kpi === false;
                const swatchCls = 'chart-kpi-swatch' +
                    (spec.isSinglePoint ? ' is-bar' : (isRule ? ' is-rule' : '')) +
                    (spec.isSinglePoint && isDisplayOnly ? ' is-display-only' : '');
                let badge = '';
                if (isRule) {
                    if (series.enabled === false) {
                        badge += '<span class="chart-kpi-badge is-off">已停用</span>';
                    }
                    if (series.counts_for_kpi === true) {
                        badge += '<span class="chart-kpi-badge is-kpi">KPI</span>';
                    } else if (series.counts_for_kpi === false) {
                        badge += '<span class="chart-kpi-badge is-display">仅展示</span>';
                    }
                } else if (series.key === 'kpi_messages') {
                    badge += '<span class="chart-kpi-badge is-kpi">KPI</span>';
                }
                const total = seriesPeriodTotal(series, data.totals);
                const unit = series.unit || '';
                const tipParts = ['当前区间 ' + Number(total).toLocaleString('zh-CN') + (unit ? ' ' + unit : '')];
                if (isRule && series.minutes) tipParts.push(series.minutes + ' 分钟');
                if (isRule) tipParts.push(series.counts_for_kpi === false ? '仅展示，不计 KPI' : '计入 KPI');
                if (isRule && series.enabled === false) tipParts.push('已停用');
                return (
                    '<button type="button" class="chart-kpi-chip' + (active ? ' active' : '') + '"' +
                        ' role="checkbox" aria-checked="' + (active ? 'true' : 'false') + '"' +
                        ' data-metric-key="' + escapeHtml(series.key) + '"' +
                        ' title="' + escapeHtml(tipParts.join(' · ')) + '">' +
                        '<span class="' + swatchCls + '" style="--swatch-color:' + escapeHtml(color) + '" aria-hidden="true"></span>' +
                        '<span>' + escapeHtml(series.name || series.key) + '</span>' +
                        badge +
                    '</button>'
                );
            }

            let html = '';
            if (summarySeries.length) {
                html += '<div class="chart-kpi-group"><span class="chart-kpi-group-label">汇总 KPI</span>' +
                    '<div class="chart-kpi-chips">' + summarySeries.map(chipHtml).join('') + '</div></div>';
            }
            html += '<div class="chart-kpi-group"><span class="chart-kpi-group-label">计算规则</span><div class="chart-kpi-chips">' +
                (ruleSeries.length ? ruleSeries.map(chipHtml).join('') : '<span class="chart-kpi-empty">暂无匹配规则</span>') +
                '</div></div>';
            chartPickerEl.innerHTML = html;

            if (chartPresetsEl) {
                const activePreset = detectPreset(allSeries, chartPrefs.selected, chartPrefs.preset);
                chartPresetsEl.querySelectorAll('[data-chart-preset]').forEach((btn) => {
                    btn.classList.toggle('is-active', btn.dataset.chartPreset === activePreset);
                });
            }
        }

        function toggleMetric(metricKey) {
            if (!lastData || !metricKey) return;
            const current = Array.isArray(chartPrefs.selected) ? chartPrefs.selected.slice() : [];
            const idx = current.indexOf(metricKey);
            if (idx >= 0) current.splice(idx, 1);
            else current.push(metricKey);
            chartPrefs = {
                preset: 'custom',
                selected: current,
                knownRules: (lastData.series || []).filter((s) => s.kind === 'rule' && s.rule_id).map((s) => s.rule_id),
            };
            savePrefs(chartPrefs);
            renderChart(lastData, { allowEmpty: true });
        }

        function applyPreset(preset) {
            if (!lastData) return;
            chartPrefs = reconcileSelection(lastData.series || [], { preset }, { ruleFilter: Boolean(RULE_ID) });
            savePrefs(chartPrefs);
            renderChart(lastData, { allowEmpty: preset === 'kpi' });
        }

        function renderChart(data, options) {
            const allowEmpty = Boolean(options && options.allowEmpty);
            const allSeries = Array.isArray(data && data.series) ? data.series : [];
            chartPrefs = reconcileSelection(allSeries, chartPrefs, {
                allowEmpty,
                ruleFilter: Boolean(RULE_ID),
            });
            savePrefs(chartPrefs);

            const spec = buildChartSpec(data, chartPrefs.selected, PALETTE_CONFIG);
            renderChartPicker(data, spec);

            const ctx = document.getElementById('timeout-chart');
            if (typeof Chart === 'undefined') {
                if (chartHintEl) { chartHintEl.hidden = false; chartHintEl.textContent = '图表库未加载，门店明细仍可查看'; }
                return;
            }

            if (chartHintEl) {
                if (!spec.labels.length || !spec.datasets.length) {
                    chartHintEl.hidden = true;
                    chartHintEl.textContent = '';
                } else if (spec.isSinglePoint) {
                    chartHintEl.hidden = false;
                    chartHintEl.textContent = '单周期对比：' + spec.labels[0];
                } else {
                    chartHintEl.hidden = true;
                    chartHintEl.textContent = '';
                }
            }

            if (!spec.labels.length || !spec.datasets.length) {
                if (chart) {
                    chart.destroy();
                    chart = null;
                }
                if (ctx) ctx.hidden = true;
                if (chartEmptyEl) {
                    chartEmptyEl.hidden = false;
                    chartEmptyEl.textContent = !spec.labels.length
                        ? '当前筛选范围内暂无趋势数据'
                        : (chartPrefs.preset === 'kpi'
                            ? '当前没有配置计入 KPI 的规则，可在统计规则中配置或切换其他指标'
                            : '请至少选择一个 KPI 指标或规则以查看图表');
                }
                return;
            }

            if (ctx) ctx.hidden = false;
            if (chartEmptyEl) chartEmptyEl.hidden = true;

            if (chart) chart.destroy();
            chart = new Chart(ctx, {
                type: spec.chartType,
                data: { labels: spec.labels, datasets: spec.datasets },
                options: {
                    responsive: true,
                    maintainAspectRatio: false,
                    interaction: { mode: 'index', intersect: false },
                    plugins: {
                        legend: {
                            position: 'bottom',
                            labels: {
                                color: colorToken('text-secondary'),
                                usePointStyle: spec.isSinglePoint,
                                boxWidth: spec.isSinglePoint ? 12 : 28,
                                padding: 14,
                            },
                            onClick: function (_ev, legendItem, legend) {
                                const ds = legend && legend.chart && legend.chart.data && legend.chart.data.datasets[legendItem.datasetIndex];
                                if (ds && ds._metricKey) toggleMetric(ds._metricKey);
                            },
                        },
                        tooltip: {
                            callbacks: {
                                label: function (context) {
                                    const ds = context.dataset || {};
                                    const val = context.parsed && context.parsed.y != null ? context.parsed.y : 0;
                                    const unit = ds._unit ? ' ' + ds._unit : '';
                                    return (ds.label || '') + ': ' + Number(val).toLocaleString('zh-CN') + unit;
                                },
                            },
                        },
                    },
                    scales: {
                        x: {
                            grid: { display: !spec.isSinglePoint, color: colorToken('chart-track') },
                            ticks: { color: colorToken('text-secondary') },
                        },
                        y: {
                            beginAtZero: true,
                            grid: { color: colorToken('chart-track') },
                            ticks: { precision: 0, color: colorToken('text-secondary') },
                        },
                    },
                },
            });
        }

    function storeHref(name) {
        const params = new URLSearchParams();
        if (lastQuery.start) params.set('start', lastQuery.start);
        if (lastQuery.end) params.set('end', lastQuery.end);
        if (lastQuery.theater) params.set('theater', lastQuery.theater);
        const query = params.toString();
        const code = arguments.length > 1 ? String(arguments[1] || '').trim().toUpperCase() : '';
        if (code) {
            return '/stores/' + encodeURIComponent(code) + (query ? '?' + query : '');
        }
        return '/store/' + encodeURIComponent(name) + (query ? '?' + query : '');
    }

        function renderTable(data) {
            const rules = (data.totals && data.totals.rules) || [];
            const thead = document.querySelector('#store-table thead');
            const tbody = document.querySelector('#store-table tbody');
            let head = '<tr><th class="num">排名</th><th data-card-title>门店</th><th>售后区域</th><th class="num">计入消息</th><th class="num">触发群数</th><th class="num">规则次数</th>';
            rules.forEach((rule) => {
                head += '<th class="num"><span class="ds-nowrap">' + escapeHtml(rule.rule_name || '未命名规则') + '</span>' + ruleHeaderBadges(rule) + '</th>';
            });
            head += '</tr>';
            thead.innerHTML = head;

            const rows = data.stores || [];
            if (!rows.length) {
                tbody.innerHTML = '<tr><td colspan="' + (6 + rules.length) + '" style="text-align:center;color:var(--color-text-secondary)">当前筛选暂无数据</td></tr>';
                return;
            }
            tbody.innerHTML = rows.map((row, idx) => {
                const st = row.store || '';
                const num = (n, extra, label) => (n && canDetails)
                    ? '<button type="button" class="sd-num"' + evAttr(Object.assign({ store: st, q: '' }, extra), st + ' · ' + label) + '>' + n + '</button>'
                    : String(n || 0);
                const storeCell = st
                    ? (canDetails ? '<a href="' + storeHref(st, row.store_code || '') + '">' + escapeHtml(st) + '</a>' : escapeHtml(st))
                    : '';
                let html = '<tr><td class="num">' + (idx + 1) + '</td><td data-card-title>' + storeCell +
                    '</td><td class="col-nowrap">' + escapeHtml(row.theater || '') +
                    '</td><td class="num">' + num(row.messages || 0, {}, '超时明细') +
                    '</td><td class="num">' + (row.rooms || 0) +
                    '</td><td class="num">' + num(row.triggers || 0, {}, '超时明细') + '</td>';
                rules.forEach((rule) => {
                    const cell = (row.by_rule || {})[rule.rule_id] || {};
                    html += '<td class="num">' + num(cell.triggers || 0, { rule_id: rule.rule_id }, rule.rule_name || '超时明细') + '</td>';
                });
                return html + '</tr>';
            }).join('');
        }

        let loadDepth = 0;

        function pushLoad(tip, buttonText) {
            loadDepth += 1;
            if (loadDepth === 1) window.AntdFeedback.setButtonLoading(filterBtn, true, buttonText);
            window.AntdFeedback.setSpin(document.getElementById('timeout-results'), true, tip || '正在查询');
        }

        function popLoad() {
            loadDepth = Math.max(0, loadDepth - 1);
            if (loadDepth > 0) return;
            window.AntdFeedback.setButtonLoading(filterBtn, false);
            window.AntdFeedback.setSpin(document.getElementById('timeout-results'), false);
        }

        async function queryChart(options) {
            if (window.StcRangePicker && !window.StcRangePicker.validateAll()) return;
            const nested = options && options.nested;
            const q = currentQuery();
            writeUrl(q);
            if (exportLink) exportLink.href = '/api/timeout/export?' + queryString(q);
            if (!nested) pushLoad('正在查询', '查询中');
            try {
                const res = await fetch('/api/timeout/chart?' + queryString(q));
                let data = {};
                try { data = await res.json(); } catch (e) { data = {}; }
                if (!res.ok) throw new Error((data && data.error) || '查询失败');
                lastQuery = q;
                lastData = data;
                renderCards(data);
                renderChart(data);
                renderTable(data);
            } catch (err) {
                if (nested) throw err;
                window.AntdFeedback.message('error', (err && err.message) || '查询失败');
            } finally {
                if (!nested) popLoad();
            }
        }

        if (chartPickerEl) {
            chartPickerEl.addEventListener('click', (ev) => {
                const chip = ev.target.closest('[data-metric-key]');
                if (!chip) return;
                toggleMetric(chip.dataset.metricKey);
            });
        }
        if (chartPresetsEl) {
            chartPresetsEl.addEventListener('click', (ev) => {
                const btn = ev.target.closest('[data-chart-preset]');
                if (!btn) return;
                applyPreset(btn.dataset.chartPreset);
            });
        }

        document.querySelectorAll('.grain-pills input').forEach((input) => {
            input.addEventListener('change', () => {
                document.querySelectorAll('.grain-pills .toggle-btn').forEach((el) => el.classList.remove('active'));
                input.closest('.toggle-btn').classList.add('active');
            });
        });

        theaterSel.addEventListener('change', fillStores);
        filterBtn.addEventListener('click', queryChart);
        storeInput.addEventListener('keydown', (ev) => {
            if (ev.key === 'Enter') queryChart();
        });
        window.addEventListener('storage', (ev) => {
            if (ev.key === RULES_SYNC_KEY) queryChart();
        });

        function applyMeta(payload) {
            meta = payload || meta;
            const urlState = readUrl();
            fillTheaters();
            ensureOption(theaterSel, urlState.theater);
            fillStores();
            if (urlState.q) storeInput.value = urlState.q;
            applyGrain(urlState.grain);
            if (urlState.start) startDate.value = urlState.start;
            if (urlState.end) endDate.value = urlState.end;
            if (window.StcRangePicker) window.StcRangePicker.sync();
            const el = document.getElementById('updated-at');
            el.textContent = meta.updated_at ? '最近更新：' + meta.updated_at : '';
        }

        async function reloadAll() {
            pushLoad('正在加载', '查询');
            try {
                const res = await fetch('/api/timeout/meta');
                let payload = {};
                try { payload = await res.json(); } catch (e) { payload = {}; }
                if (!res.ok) throw new Error((payload && payload.error) || '加载失败');
                applyMeta(payload);
                await queryChart({ nested: true });
            } catch (err) {
                window.AntdFeedback.message('error', '页面数据加载失败');
                if (!endDate.value) endDate.value = localISODate();
            } finally {
                popLoad();
            }
        }

        reloadAll();
    });
})(typeof window !== 'undefined' ? window : globalThis);
