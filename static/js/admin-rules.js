/* 超时计算规则管理：列表 / 新建 / 编辑（带生效日的版本）/ 后台重算进度 */
document.addEventListener('DOMContentLoaded', () => {
    'use strict';
    const FB = window.AntdFeedback;
    const DAY = ['', '一', '二', '三', '四', '五', '六', '日'];
    const $ = (id) => document.getElementById(id);
    const esc = (t) => FB.escapeHtml(String(t == null ? '' : t));
    const tableEl = $('rules-table');
    let canEdit = !tableEl || tableEl.dataset.canEdit !== '0';
    let rules = [];
    let editing = null;
    let polling = null;
    let pollAttempts = 0, pollErrors = 0, pollStopped = false;
    window.addEventListener('pagehide', () => { pollStopped = true; clearTimeout(polling); });

    const today = () => new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit' }).format(new Date());
    const daysHtml = (list) => (list.length === 7 ? '<span class="ds-nowrap">每天</span>' : list.map((d) => '<span class="ds-nowrap">周' + esc(DAY[d]) + '</span>').join('、'));
    const THIRTY_MINUTE_RULE_ID = '2055182790919555459';
    function isThirtyMinuteRule(group, minutes) {
        return String((group && group.rule_key) || '') === THIRTY_MINUTE_RULE_ID && Number(minutes) === 30;
    }
    const monthStart = () => today().slice(0, 7) + '-01';

    function ruleLogHref(ruleId) {
        const params = new URLSearchParams();
        params.set('rule_id', String(ruleId || ''));
        params.set('start', monthStart());
        params.set('end', today());
        return '/timeout?' + params.toString();
    }

    function notifyRulesChanged() {
        try { localStorage.setItem('stc_rules_updated_at', String(Date.now())); } catch (e) {}
    }

    async function api(url, body, method) {
        const init = { credentials: 'same-origin', redirect: 'error' };
        if (method) {
            init.method = method;
            if (body !== undefined) {
                init.headers = { 'Content-Type': 'application/json' };
                init.body = JSON.stringify(body);
            }
        } else if (body === undefined) {
            init.signal = AbortSignal.timeout(10000);
        } else {
            init.method = 'POST';
            init.headers = { 'Content-Type': 'application/json' };
            init.body = JSON.stringify(body);
        }
        const res = await fetch(url, init);
        let j = {};
        try { j = await res.json(); } catch (e) { j = {}; }
        if (!res.ok) { const error = new Error(j.error || ('请求失败 ' + res.status)); error.status = res.status; throw error; }
        return j;
    }

    function render(payload) {
        if (payload && typeof payload.can_edit === 'boolean') canEdit = payload.can_edit;
        rules = payload.rules || [];
        const tbody = document.querySelector('#rules-table tbody');
        tbody.innerHTML = rules.length ? rules.map((g, i) => {
            const c = g.current;
            const logHref = ruleLogHref(c.rule_key);
            const hist = g.history.length > 1 ? '<div class="hist">历史版本：' + g.history.slice(1).map((h) =>
                esc(h.effective_from + ' ~ ' + (h.effective_to || '…') + ' · ' + h.minutes + ' 分钟 · ' + h.start_time + '-' + h.end_time + (h.enabled ? '' : ' · 停用'))).join('<br>') + '</div>' : '';
            const auditBits = [c.updated_by ? '更新人：' + c.updated_by : '', c.updated_at ? String(c.updated_at).slice(0, 16) : ''].filter(Boolean);
            const audit = auditBits.length ? '<div class="hist">' + esc(auditBits.join(' · ')) + '</div>' : '';
            const writeOps = canEdit
                ? '<button type="button" class="ant-btn ant-btn-sm" data-edit="' + i + '"><svg class="ai" aria-hidden="true"><use href="#i-edit"/></svg>编辑</button>' +
                  '<button type="button" class="ant-btn ant-btn-sm" data-toggle="' + i + '">' + (c.enabled ? '停用' : '启用') + '</button>' +
                  '<button type="button" class="ant-btn ant-btn-sm ant-btn-danger" data-delete="' + i + '"><svg class="ai" aria-hidden="true"><use href="#i-delete"/></svg>删除</button>'
                : '';
            return '<tr><td data-card-title><strong class="rule-name ds-text-pretty">' + esc(c.name) + '</strong>' + (c.note ? '<div class="hist ds-text-pretty">' + esc(c.note) + '</div>' : '') + audit + hist + '</td>' +
                '<td><span class="ds-nowrap">' + esc(c.minutes) + ' 分钟</span></td><td>' + daysHtml(c.days) + '</td><td><span class="ds-nowrap">' + esc(c.start_time + ' - ' + c.end_time) + '</span></td>' +
                '<td><span class="ds-nowrap">' + esc(c.effective_from) + ' 起</span>' + (c.effective_to ? '<br>至 <span class="ds-nowrap">' + esc(c.effective_to) + '</span>' : '') + '</td>' +
                '<td>' + (c.enabled ? '<span class="ant-tag ant-tag-success">启用</span>' : '<span class="ant-tag">停用</span>') + '</td>' +
                '<td>' + (c.counts_for_kpi ? '<span class="ant-tag ant-tag-processing">计入 KPI</span>' : '<span class="ant-tag ant-tag-warning kpi-off">仅展示，不计 KPI</span>') + '</td>' +
                '<td><div class="ops"><a class="ant-btn ant-btn-sm" data-rule-log="' + i + '" href="' + esc(logHref) + '"><svg class="ai" aria-hidden="true"><use href="#i-right"/></svg>查看触发记录</a>' +
                writeOps + '</div></td></tr>';
        }).join('') : '<tr><td colspan="8" class="cl-muted" style="text-align:center">暂无规则</td></tr>';
        const a = payload.archive || {};
        $('archive-info').textContent = a.days ? '已覆盖消息记录 ' + a.from + ' ~ ' + a.to + '（' + a.days + ' 天）' : '暂无消息记录';
        const r = payload.last_run;
        if (r) {
            $('last-run-block').hidden = false;
            const card = (t, v, h) => '<div class="card"><h4>' + esc(t) + '</h4><div class="big-number" style="font-size:28px">' + esc(v) + '</div><div class="sub-stat">' + esc(h) + '</div></div>';
            $('last-run').innerHTML = card('区间', r.days + ' 天', r.start + ' ~ ' + r.end) + card('规则命中', r.total, '含同一消息多规则') +
                card('计入', r.valid, '有效超时消息') + card('规则过滤剔除', r.rule_excluded, '重复/话术/寒暄/@/连发') +
                card('智能复核剔除', r.llm_excluded, '复核判定无需回复') + card('完成于', (r.finished_at || '').slice(5, 16), ({ cron: '定时更新', cli: '手动计算', restore: '手动计算' })[r.label] || r.label || '');
        }
        showJob(payload.job);
    }

    async function load() {
        try { render(await api('/api/admin/rules')); } catch (e) { FB.message('error', e.message); }
    }

    function showJob(job) {
        if (!job || job.status === 'idle') { $('job-block').hidden = true; return; }
        const pct = job.total ? Math.round((job.done / job.total) * 100) : (job.status === 'done' ? 100 : 0);
        $('job-block').hidden = job.status === 'done' && !polling;
        $('job-phase').textContent = (job.label ? job.label + '：' : '') + (job.status === 'error' ? '失败 ' + (job.error || '') : job.phase || '');
        $('job-count').textContent = job.total ? job.done + ' / ' + job.total + ' 天' : '';
        $('job-bg').style.width = pct + '%';
        $('job-text').textContent = pct + '%';
        const bar = $('job-bar');
        bar.classList.remove('ant-progress-status-active', 'ant-progress-status-success', 'ant-progress-status-exception');
        bar.classList.add(job.status === 'error' ? 'ant-progress-status-exception' : job.status === 'done' ? 'ant-progress-status-success' : 'ant-progress-status-active');
        if (job.status === 'running' && !polling && !pollStopped) poll();
    }

    function poll() {
        polling = setTimeout(async () => {
            if (pollStopped) return;
            pollAttempts += 1;
            try {
                const job = await api('/api/admin/job');
                pollErrors = 0;
                showJob(job);
                if (job.status !== 'running') {
                    clearTimeout(polling); polling = null;
                    if (job.status === 'done') {
                        const r = job.result || {};
                        FB.notification('success', '重算完成', r.start + ' ~ ' + r.end + '：计入 ' + r.valid + '，规则剔除 ' + r.rule_excluded + '，智能复核剔除 ' + r.llm_excluded);
                    } else FB.notification('error', '重算失败', job.error || '');
                    load();
                    return;
                }
            } catch (e) {
                pollErrors += 1;
                if (e.status === 401 || e.status === 403) pollStopped = true;
            }
            polling = null;
            if (pollStopped || pollErrors >= 3 || pollAttempts >= 120) {
                pollStopped = true;
                FB.message('warning', '进度查询已暂停，请稍后手动刷新');
                return;
            }
            poll();
        }, 1500);
    }

    const form = $('rule-form');
    if (!form) {
        load();
        return;
    }
    let kpiConfirmedKey = null;
    let modalSession = 0;
    let submitInFlight = false;
    function syncModalScrollLock() {
        const anyOpen = !($('rule-modal').hidden && $('kpi-confirm').hidden && $('delete-confirm').hidden && $('toggle-confirm').hidden);
        document.documentElement.classList.toggle('rule-modal-lock', anyOpen);
        document.body.classList.toggle('rule-modal-lock', anyOpen);
    }
    function openModal(i) {
        modalSession += 1;
        if (!$('kpi-confirm').hidden) finishKpiConfirm(false);
        editing = i == null ? null : rules[i];
        kpiConfirmedKey = null;
        const c = editing ? editing.current : { name: '', minutes: 30, days: [1, 2, 3, 4, 5], start_time: '09:00', end_time: '20:00', enabled: true, counts_for_kpi: true, note: '' };
        $('rule-title').textContent = editing ? '编辑规则' : '新建规则';
        form.name.value = c.name; form.minutes.value = c.minutes;
        form.querySelectorAll('[name=days]').forEach((el) => { el.checked = c.days.indexOf(Number(el.value)) >= 0; });
        form.start.value = c.start_time; form.end.value = c.end_time;
        form.effective_from.value = editing ? today() : today();
        form.enabled.checked = !!c.enabled; form.counts_for_kpi.checked = c.counts_for_kpi !== false; form.note.value = c.note || '';
        const tipEl = $('rule-tip');
        if (tipEl) tipEl.hidden = !editing;
        $('rule-error').hidden = true;
        $('rule-mask').hidden = false; $('rule-modal').hidden = false;
        syncModalScrollLock();
        requestAnimationFrame(() => { $('rule-mask').classList.add('on'); $('rule-modal').classList.add('on'); });
        form.name.focus();
    }
    function closeModal() {
        modalSession += 1;
        if (!$('kpi-confirm').hidden) finishKpiConfirm(false);
        form.inert = false;
        form.removeAttribute('inert');
        const mask = $('rule-mask'), modal = $('rule-modal');
        mask.classList.remove('on'); modal.classList.remove('on');
        if (matchMedia('(prefers-reduced-motion: reduce)').matches) { mask.hidden = true; modal.hidden = true; syncModalScrollLock(); return; }
        setTimeout(() => { mask.hidden = true; modal.hidden = true; syncModalScrollLock(); }, 200);
    }

    let confirmResolve = null;
    function finishKpiConfirm(ok) {
        const mask = $('kpi-confirm-mask'), modal = $('kpi-confirm');
        mask.classList.remove('on'); modal.classList.remove('on');
        mask.hidden = true; modal.hidden = true;
        syncModalScrollLock();
        form.inert = false;
        form.removeAttribute('inert');
        const resolve = confirmResolve;
        confirmResolve = null;
        if (resolve) resolve(!!ok);
    }
    function confirmKpi() {
        if (confirmResolve) finishKpiConfirm(false);
        return new Promise((resolve) => {
            confirmResolve = resolve;
            form.inert = true;
            form.setAttribute('inert', '');
            $('kpi-confirm-mask').hidden = false;
            $('kpi-confirm').hidden = false;
            syncModalScrollLock();
            requestAnimationFrame(() => {
                $('kpi-confirm-mask').classList.add('on');
                $('kpi-confirm').classList.add('on');
            });
            $('kpi-confirm-cancel').focus();
        });
    }
    function kpiConfirmKey() {
        return String((editing && editing.rule_key) || '__new__') + '|' + Number(form.minutes.value);
    }
    async function confirmKpiIfNeeded() {
        if (!form.counts_for_kpi.checked) return true;
        if (isThirtyMinuteRule(editing, form.minutes.value)) return true;
        const key = kpiConfirmKey();
        if (kpiConfirmedKey === key) return true;
        const ok = await confirmKpi();
        if (ok) kpiConfirmedKey = key;
        return ok;
    }
    async function submit(body, key) {
        const res = await api('/api/admin/rules' + (key ? '/' + encodeURIComponent(key) : ''), body);
        notifyRulesChanged();
        FB.message('success', res.started ? '已保存，正在从 ' + res.recompute_from + ' 起重算' : '已保存；已有重算在进行，完成后请再点「全部重算」');
        await load();
        if (res.job) showJob(res.job);
    }
    form.counts_for_kpi.addEventListener('change', async () => {
        if (!form.counts_for_kpi.checked || isThirtyMinuteRule(editing, form.minutes.value)) return;
        const ok = await confirmKpiIfNeeded();
        if (!ok) form.counts_for_kpi.checked = false;
    });
    form.addEventListener('submit', async (ev) => {
        ev.preventDefault();
        if (submitInFlight) return;
        const session = modalSession;
        submitInFlight = true;
        try {
            if (!(await confirmKpiIfNeeded())) {
                if (session !== modalSession) return;
                form.counts_for_kpi.checked = false;
                return;
            }
            if (session !== modalSession) return;
            const body = {
                name: form.name.value.trim(), minutes: Number(form.minutes.value),
                days: Array.from(form.querySelectorAll('[name=days]:checked')).map((el) => Number(el.value)),
                start: form.start.value, end: form.end.value, effective_from: form.effective_from.value,
                enabled: form.enabled.checked, counts_for_kpi: form.counts_for_kpi.checked, note: form.note.value.trim(),
            };
            const btn = $('rule-save');
            FB.setButtonLoading(btn, true);
            try { await submit(body, editing && editing.rule_key); closeModal(); }
            catch (e) { $('rule-error').hidden = false; $('rule-error').textContent = e.message; FB.message('error', e.message); }
            finally { FB.setButtonLoading(btn, false); }
        } finally {
            submitInFlight = false;
        }
    });
    let deletingRule = null;
    function openDeleteConfirm(g) {
        deletingRule = g;
        $('delete-confirm-title').textContent = '确认删除规则「' + g.current.name + '」？';
        $('delete-confirm-content').textContent = '删除后将移除该规则及其全部历史版本，并自动重算受影响日期的超时统计。';
        $('delete-confirm-mask').hidden = false;
        $('delete-confirm').hidden = false;
        syncModalScrollLock();
        requestAnimationFrame(() => {
            $('delete-confirm-mask').classList.add('on');
            $('delete-confirm').classList.add('on');
        });
        $('delete-confirm-cancel').focus();
    }
    function closeDeleteConfirm() {
        deletingRule = null;
        $('delete-confirm-mask').classList.remove('on');
        $('delete-confirm').classList.remove('on');
        $('delete-confirm-mask').hidden = true;
        $('delete-confirm').hidden = true;
        syncModalScrollLock();
    }

    let togglingRule = null;
    function openToggleConfirm(g) {
        togglingRule = g;
        $('toggle-confirm-title').textContent = '确认停用规则「' + g.current.name + '」？';
        $('toggle-confirm-content').textContent = '停用后自今日起该规则不再计入新超时，并自动重算受影响日期的统计数据。';
        $('toggle-confirm-mask').hidden = false;
        $('toggle-confirm').hidden = false;
        syncModalScrollLock();
        requestAnimationFrame(() => {
            $('toggle-confirm-mask').classList.add('on');
            $('toggle-confirm').classList.add('on');
        });
        $('toggle-confirm-cancel').focus();
    }
    function closeToggleConfirm() {
        togglingRule = null;
        $('toggle-confirm-mask').classList.remove('on');
        $('toggle-confirm').classList.remove('on');
        $('toggle-confirm-mask').hidden = true;
        $('toggle-confirm').hidden = true;
        syncModalScrollLock();
    }

    document.querySelector('#rules-table').addEventListener('click', async (ev) => {
        const ed = ev.target.closest('[data-edit]');
        if (ed) { openModal(Number(ed.dataset.edit)); return; }
        const del = ev.target.closest('[data-delete]');
        if (del) {
            const target = rules[Number(del.dataset.delete)];
            if (target) openDeleteConfirm(target);
            return;
        }
        const tg = ev.target.closest('[data-toggle]');
        if (!tg) return;
        const g = rules[Number(tg.dataset.toggle)]; const c = g.current;
        if (c.enabled) {
            openToggleConfirm(g);
            return;
        }
        FB.setButtonLoading(tg, true);
        try {
            await submit({ name: c.name, minutes: c.minutes, days: c.days, start: c.start_time, end: c.end_time,
                effective_from: today(), enabled: true, counts_for_kpi: c.counts_for_kpi, note: c.note }, g.rule_key);
        } catch (e) { FB.message('error', e.message); }
        finally { FB.setButtonLoading(tg, false); }
    });
    $('toggle-confirm-mask').addEventListener('click', closeToggleConfirm);
    $('toggle-confirm-cancel').addEventListener('click', closeToggleConfirm);
    $('toggle-confirm-ok').addEventListener('click', async () => {
        if (!togglingRule) return;
        const g = togglingRule; const c = g.current;
        const btn = $('toggle-confirm-ok');
        FB.setButtonLoading(btn, true);
        try {
            await submit({ name: c.name, minutes: c.minutes, days: c.days, start: c.start_time, end: c.end_time,
                effective_from: today(), enabled: false, counts_for_kpi: c.counts_for_kpi, note: c.note }, g.rule_key);
            closeToggleConfirm();
        } catch (e) {
            FB.message('error', e.message);
        } finally {
            FB.setButtonLoading(btn, false);
        }
    });
    $('delete-confirm-mask').addEventListener('click', closeDeleteConfirm);
    $('delete-confirm-cancel').addEventListener('click', closeDeleteConfirm);
    $('delete-confirm-ok').addEventListener('click', async () => {
        if (!deletingRule) return;
        const target = deletingRule;
        const btn = $('delete-confirm-ok');
        FB.setButtonLoading(btn, true);
        try {
            const res = await api('/api/admin/rules/' + encodeURIComponent(target.rule_key), undefined, 'DELETE');
            closeDeleteConfirm();
            notifyRulesChanged();
            FB.message('success', res.started ? '已删除规则，正在重算统计' : '已删除规则');
            await load();
            if (res.job) showJob(res.job);
        } catch (e) {
            FB.message('error', e.message);
        } finally {
            FB.setButtonLoading(btn, false);
        }
    });
    if ($('btn-new')) $('btn-new').addEventListener('click', () => openModal(null));
    if ($('rule-x')) $('rule-x').addEventListener('click', closeModal);
    if ($('rule-cancel')) $('rule-cancel').addEventListener('click', closeModal);
    if ($('rule-mask')) $('rule-mask').addEventListener('click', closeModal);
    if ($('kpi-confirm-mask')) $('kpi-confirm-mask').addEventListener('click', () => finishKpiConfirm(false));
    if ($('kpi-confirm-cancel')) $('kpi-confirm-cancel').addEventListener('click', () => finishKpiConfirm(false));
    if ($('kpi-confirm-ok')) $('kpi-confirm-ok').addEventListener('click', () => finishKpiConfirm(true));
    document.addEventListener('keydown', (e) => {
        if (e.key !== 'Escape') return;
        if ($('delete-confirm') && !$('delete-confirm').hidden) closeDeleteConfirm();
        else if ($('toggle-confirm') && !$('toggle-confirm').hidden) closeToggleConfirm();
        else if ($('kpi-confirm') && !$('kpi-confirm').hidden) finishKpiConfirm(false);
        else if ($('rule-modal') && !$('rule-modal').hidden) closeModal();
    });
    if ($('btn-recompute')) $('btn-recompute').addEventListener('click', async () => {
        const btn = $('btn-recompute');
        FB.setButtonLoading(btn, true);
        try {
            const r = await api('/api/admin/recompute', {});
            FB.message(r.started ? 'info' : 'warning', r.started ? '已开始全部重算' : '已有重算在进行');
            showJob(r.job);
        } catch (e) { FB.message('error', e.message); }
        finally { FB.setButtonLoading(btn, false); }
    });
    load();
});
