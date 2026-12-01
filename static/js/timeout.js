document.addEventListener('DOMContentLoaded', () => {
    const theme = getComputedStyle(document.documentElement);
    const colorToken = (name) => theme.getPropertyValue(`--color-${name}`).trim();
    const PALETTE = ['chart-6-active', 'chart-1-active', 'chart-5', 'chart-8', 'chart-3', 'chart-9'].map(colorToken);
    let chart;
    let meta = { theaters: [], stores: [], rules: [] };
    const RULE_ID = (new URLSearchParams(location.search).get('rule_id') || '').trim();

    const theaterSel = document.getElementById('theater-select');
    const storeInput = document.getElementById('store-input');
    const storeList = document.getElementById('store-list');
    const startDate = document.getElementById('start-date');
    const endDate = document.getElementById('end-date');
    const filterBtn = document.getElementById('filter-btn');
    const exportLink = document.getElementById('export-link');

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
        opt0.textContent = '全国 / 全部战区';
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

    function renderCards(data) {
        const totals = data.totals || {};
        document.getElementById('total-cards').innerHTML =
            cardHtml('计入超时的消息', totals.messages || 0, '去重后的客户消息 · 点击看明细', {}) +
            cardHtml('规则触发次数', totals.triggers || 0, '各规则合计，一条消息可计多次', {}) +
            cardHtml('触发群数', totals.rooms || 0, '有超时计入的客户群') +
            cardHtml('涉及门店', totals.stores || 0, '当前筛选范围内') +
            cardHtml('已剔除', totals.excluded || 0, '规则过滤 + DeepSeek 复核（其中 DeepSeek ' + (totals.llm_excluded || 0) + '）', { status: 'excluded' });

        const ruleCards = document.getElementById('rule-cards');
        const rules = totals.rules || [];
        if (!rules.length) {
            ruleCards.innerHTML = '';
            return;
        }
        ruleCards.innerHTML = rules.map((rule) => {
            const displayOnly = window.stcKpiTag && window.stcKpiTag(rule.rule_name);
            return cardHtml(
                rule.rule_name || rule.rule_id,
                rule.triggers || 0,
                (displayOnly ? '仅展示，不计 KPI · ' : '') + '消息 ' + (rule.messages || 0) + ' · 群 ' + (rule.rooms || 0) + ' · 点击看明细',
                { rule_id: rule.rule_id },
                displayOnly ? '' : '规则触发统计（同一消息先命中 10 分钟规则时记为重复触发），评分口径见超时评分'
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
    function cardHtml(title, value, hint, extra, note) {
        const click = extra ? ' sd-clickable" role="button" tabindex="0"' + evAttr(extra, title + ' · 明细') + ' title="点击查看明细' : '';
        const noteAttr = note ? ' title="' + escapeHtml(note) + '"' : '';
        const noteIcon = note
            ? '<span class="rule-card-info" role="img" title="' + escapeHtml(note) + '" aria-label="' + escapeHtml(note) + '"><svg class="ai" aria-hidden="true"><use href="#i-info-circle"/></svg></span>'
            : '';
        return (
            '<div class="card' + click + '">' +
                '<h4' + noteAttr + '>' + escapeHtml(title) + noteIcon + '</h4>' +
                '<div class="big-number" style="font-size:32px">' + value + '</div>' +
                '<div class="sub-stat">' + escapeHtml(hint) + '</div>' +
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

    function renderChart(data) {
        if (typeof Chart === 'undefined') {
            document.querySelector('.chart-hint').textContent = '图表库未加载，门店明细仍可查看';
            return;
        }
        const ctx = document.getElementById('timeout-chart');
        const datasets = (data.series || []).map((series, idx) => {
            const color = PALETTE[idx % PALETTE.length];
            const isMsg = series.key === 'messages';
            return {
                label: series.name,
                data: series.data,
                borderColor: color,
                backgroundColor: color,
                borderDash: isMsg ? [] : [6, 4],
                borderWidth: isMsg ? 3 : 2,
                tension: 0.25,
                pointRadius: data.labels.length > 40 ? 0 : 3,
                fill: false,
            };
        });
        if (chart) chart.destroy();
        chart = new Chart(ctx, {
            type: 'line',
            data: { labels: data.labels || [], datasets },
            options: {
                responsive: true,
                maintainAspectRatio: false,
                interaction: { mode: 'index', intersect: false },
                plugins: {
                    legend: { position: 'bottom', labels: { color: colorToken('text-secondary') } },
                },
                scales: {
                    x: { grid: { color: colorToken('chart-track') }, ticks: { color: colorToken('text-secondary') } },
                    y: { beginAtZero: true, grid: { color: colorToken('chart-track') }, ticks: { precision: 0, color: colorToken('text-secondary') } },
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
        return '/store/' + encodeURIComponent(name) + (query ? '?' + query : '');
    }

    function renderTable(data) {
        const rules = (data.totals && data.totals.rules) || [];
        const thead = document.querySelector('#store-table thead');
        const tbody = document.querySelector('#store-table tbody');
        let head = '<tr><th>排名</th><th data-card-title>门店</th><th>战区</th><th>计入消息</th><th>触发群数</th><th>规则次数</th>';
        rules.forEach((rule) => {
            head += '<th>' + escapeHtml(rule.rule_name || rule.rule_id) + (window.stcKpiTag ? window.stcKpiTag(rule.rule_name) : '') + '</th>';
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
            const num = (n, extra, label) => n ? '<button type="button" class="sd-num"' + evAttr(Object.assign({ store: st, q: '' }, extra), st + ' · ' + label) + '>' + n + '</button>' : '0';
            let html = '<tr><td>' + (idx + 1) + '</td><td>' + (st ? '<a href="' + storeHref(st) + '">' + escapeHtml(st) + '</a>' : '') +
                '</td><td>' + escapeHtml(row.theater || '') +
                '</td><td>' + num(row.messages || 0, {}, '超时明细') +
                '</td><td>' + (row.rooms || 0) +
                '</td><td>' + num(row.triggers || 0, {}, '超时明细') + '</td>';
            rules.forEach((rule) => {
                const cell = (row.by_rule || {})[rule.rule_id] || {};
                html += '<td>' + num(cell.triggers || 0, { rule_id: rule.rule_id }, rule.rule_name || '超时明细') + '</td>';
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
        exportLink.href = '/api/timeout/export?' + queryString(q);
        if (!nested) pushLoad('正在查询', '查询中');
        try {
            const res = await fetch('/api/timeout/chart?' + queryString(q));
            let data = {};
            try { data = await res.json(); } catch (e) { data = {}; }
            if (!res.ok) throw new Error((data && data.error) || '查询失败');
            lastQuery = q;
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
        el.textContent = meta.updated_at
            ? '最近计算：' + meta.updated_at + ' · 会话存档自动计算'
            : '会话存档自动计算，每天 00:00 / 12:00 同步';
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
