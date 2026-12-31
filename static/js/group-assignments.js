/* 客户群归属管理：可搜索门店下拉、单条/批量指派透传与即时刷新 */
(function () {
    'use strict';

    var FB = window.AntdFeedback;

    function toast(kind, msg) {
        if (window.MheroFeedback && typeof window.MheroFeedback.toast === 'function') {
            window.MheroFeedback.toast(msg, kind);
            return;
        }
        if (FB && typeof FB.message === 'function') FB.message(kind, msg);
    }

    function setBtnLoading(btn, on) {
        if (!btn) return;
        if (FB && typeof FB.setButtonLoading === 'function') {
            FB.setButtonLoading(btn, on);
            return;
        }
        btn.disabled = !!on;
    }

    /* 1. 全选与批量指派条 */
    var allChk = document.getElementById('chk-all');
    var batchBar = document.getElementById('batch-bar');
    var batchCnt = document.getElementById('batch-count');
    function refreshBatchBar() {
        if (!batchBar || !batchCnt) return;
        var checked = document.querySelectorAll('.grp-chk:checked').length;
        batchCnt.textContent = String(checked);
        batchBar.hidden = checked === 0;
        if (allChk) {
            var allBoxes = document.querySelectorAll('.grp-chk');
            allChk.checked = allBoxes.length > 0 && checked === allBoxes.length;
            allChk.indeterminate = checked > 0 && checked < allBoxes.length;
        }
    }
    if (allChk) {
        allChk.addEventListener('change', function () {
            document.querySelectorAll('.grp-chk').forEach(function (c) { c.checked = allChk.checked; });
            refreshBatchBar();
        });
    }
    document.addEventListener('change', function (e) {
        if (e.target && e.target.classList && e.target.classList.contains('grp-chk')) {
            refreshBatchBar();
        }
    });

    /* 2. 可搜索门店下拉组件（ga-combo）：共享门店 JSON + body 悬浮层 */
    var storesDataEl = document.getElementById('ga-active-stores-json');
    var portal = document.getElementById('ga-combo-portal');
    if (storesDataEl && portal) {
        var STORES = [];
        try { STORES = JSON.parse(storesDataEl.textContent || '[]'); } catch (_e) { STORES = []; }
        var STORE_BY_CODE = {};
        STORES.forEach(function (s) {
            s._search = (
                (s.code || '') + ' ' + (s.name || '') + ' ' + (s.region || '') + ' ' +
                (s.city || '') + ' ' + (s.province || '')
            ).toLowerCase();
            s._label = (s.region ? s.region + ' · ' : '') + (s.name || '');
            if (s.code) STORE_BY_CODE[s.code] = s;
        });

        var activeCombo = null;
        var activeIdx = -1;
        var renderedOpts = [];

        function esc(str) {
            return String(str == null ? '' : str).replace(/[&<>"']/g, function (ch) {
                return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch];
            });
        }

        function comboEls(wrap) {
            return {
                input: wrap.querySelector('.ga-combo-input'),
                code: wrap.querySelector('input[name="target_code"]'),
                status: wrap.querySelector('input[name="status"]'),
                clearBtn: wrap.querySelector('.ga-combo-clear')
            };
        }

        function syncClearBtn(wrap) {
            var els = comboEls(wrap);
            var show = !!(els.code.value || els.input.value);
            if (els.clearBtn) els.clearBtn.hidden = !show;
            wrap.classList.toggle('has-clear', show);
        }

        function applyValue(wrap, codeVal, labelText) {
            var els = comboEls(wrap);
            var mappedStatus = wrap.getAttribute('data-mapped-status') || 'assigned';
            els.code.value = codeVal;
            if (els.status) {
                if (codeVal === '__non_store__') els.status.value = 'non_store';
                else if (codeVal) els.status.value = mappedStatus;
                else els.status.value = 'pending';
            }
            els.input.value = labelText;
            els.input.dataset.committedLabel = labelText;
            syncClearBtn(wrap);
        }

        function positionPortal(wrap) {
            var rect = wrap.getBoundingClientRect();
            var vw = window.innerWidth || document.documentElement.clientWidth;
            var vh = window.innerHeight || document.documentElement.clientHeight;
            var w = Math.max(rect.width, 300);
            if (w > vw - 16) w = vw - 16;
            var left = Math.min(Math.max(8, rect.left), vw - w - 8);
            portal.style.width = w + 'px';
            portal.style.left = left + 'px';
            var spaceBelow = vh - rect.bottom - 12;
            var spaceAbove = rect.top - 12;
            if (spaceBelow < 240 && spaceAbove > spaceBelow) {
                portal.style.top = 'auto';
                portal.style.bottom = (vh - rect.top + 4) + 'px';
            } else {
                portal.style.bottom = 'auto';
                portal.style.top = (rect.bottom + 4) + 'px';
            }
        }

        function highlightActive() {
            var btns = portal.querySelectorAll('.ga-combo-opt');
            btns.forEach(function (b, i) {
                var on = i === activeIdx;
                b.classList.toggle('is-active', on);
                if (on && b.scrollIntoView) b.scrollIntoView({ block: 'nearest' });
            });
        }

        function buildOptions(wrap, query) {
            var els = comboEls(wrap);
            var curCode = els.code.value || '';
            var nonStoreLabel = wrap.getAttribute('data-non-store-label') || '非门店';
            var pendingLabel = wrap.getAttribute('data-pending-label') || '保持待分配';
            var q = String(query || '').trim().toLowerCase();
            var tokens = q ? q.split(/\s+/).filter(Boolean) : [];
            var html = '<div class="ga-combo-list">';
            renderedOpts = [];

            function pushOpt(code, label, meta, cls) {
                var idx = renderedOpts.length;
                renderedOpts.push({ code: code, label: label });
                var sel = (curCode === code && (code !== '' || (els.status && els.status.value === 'pending'))) ? ' is-selected' : '';
                html += '<button type="button" class="ga-combo-opt' + (cls ? ' ' + cls : '') + sel + '" data-opt-idx="' + idx + '" role="option">'
                    + '<span class="ga-combo-opt-main">' + esc(label) + '</span>'
                    + (meta ? '<span class="ga-combo-opt-meta">' + esc(meta) + '</span>' : '')
                    + '</button>';
            }

            if (!tokens.length) {
                var rawCands = wrap.getAttribute('data-candidates');
                if (rawCands) {
                    try {
                        var cands = JSON.parse(rawCands);
                        var validCands = (cands || []).filter(function (c) { return c && c.code && STORE_BY_CODE[c.code]; });
                        if (validCands.length) {
                            html += '<div class="ga-combo-group">推荐门店</div>';
                            validCands.slice(0, 4).forEach(function (c) {
                                var st = STORE_BY_CODE[c.code];
                                pushOpt(st.code, st._label, st.code, '');
                            });
                        }
                    } catch (_e) {}
                }
                html += '<div class="ga-combo-group">快捷状态</div>';
                pushOpt('', pendingLabel, '待分配', 'is-special');
                pushOpt('__non_store__', nonStoreLabel, '非门店', 'is-special');
            }

            var matches = STORES.filter(function (s) {
                if (!tokens.length) return true;
                return tokens.every(function (t) { return s._search.indexOf(t) !== -1; });
            });

            html += '<div class="ga-combo-group">' + (tokens.length ? ('匹配门店（' + matches.length + ' / ' + STORES.length + '）') : ('全部在网门店（' + STORES.length + ' 家）')) + '</div>';
            if (matches.length) {
                matches.forEach(function (st) {
                    pushOpt(st.code, st._label, st.code, '');
                });
            } else {
                html += '<div class="ga-combo-empty">未找到匹配门店，可输入城市、门店名或店代码重试</div>';
            }

            html += '</div>';
            html += '<div class="ga-combo-foot"><span>按店名 / 编码 / 城市 / 区域搜索</span><span>上下键选择 · Enter 确认</span></div>';
            portal.innerHTML = html;
            activeIdx = renderedOpts.length ? 0 : -1;
            highlightActive();
        }

        function openCombo(wrap, initialQuery) {
            if (activeCombo && activeCombo !== wrap) activeCombo.classList.remove('is-open');
            activeCombo = wrap;
            wrap.classList.add('is-open');
            buildOptions(wrap, initialQuery);
            portal.hidden = false;
            positionPortal(wrap);
        }

        function closeCombo(restoreCommitted) {
            if (activeCombo) {
                activeCombo.classList.remove('is-open');
                if (restoreCommitted) {
                    var els = comboEls(activeCombo);
                    var committed = els.input.dataset.committedLabel;
                    if (typeof committed === 'string') {
                        els.input.value = committed;
                        syncClearBtn(activeCombo);
                    }
                }
            }
            portal.hidden = true;
            activeCombo = null;
            activeIdx = -1;
        }

        document.querySelectorAll('[data-ga-combo]').forEach(function (wrap) {
            var els = comboEls(wrap);
            els.input.dataset.committedLabel = els.input.value;
            syncClearBtn(wrap);

            els.input.addEventListener('focus', function () {
                els.input.select();
                openCombo(wrap, '');
            });
            els.input.addEventListener('click', function () {
                if (activeCombo !== wrap) openCombo(wrap, '');
            });
            els.input.addEventListener('input', function () {
                syncClearBtn(wrap);
                if (activeCombo !== wrap) openCombo(wrap, els.input.value);
                else { buildOptions(wrap, els.input.value); positionPortal(wrap); }
            });
            els.input.addEventListener('keydown', function (e) {
                if (portal.hidden) {
                    if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
                        e.preventDefault();
                        openCombo(wrap, '');
                    }
                    return;
                }
                if (e.key === 'ArrowDown') {
                    e.preventDefault();
                    if (renderedOpts.length) { activeIdx = (activeIdx + 1) % renderedOpts.length; highlightActive(); }
                } else if (e.key === 'ArrowUp') {
                    e.preventDefault();
                    if (renderedOpts.length) { activeIdx = (activeIdx - 1 + renderedOpts.length) % renderedOpts.length; highlightActive(); }
                } else if (e.key === 'Enter') {
                    if (activeIdx >= 0 && renderedOpts[activeIdx]) {
                        e.preventDefault();
                        var picked = renderedOpts[activeIdx];
                        applyValue(wrap, picked.code, picked.code ? picked.label : '');
                        closeCombo(false);
                    }
                } else if (e.key === 'Escape') {
                    e.preventDefault();
                    closeCombo(true);
                }
            });

            if (els.clearBtn) {
                els.clearBtn.addEventListener('mousedown', function (e) { e.preventDefault(); });
                els.clearBtn.addEventListener('click', function () {
                    applyValue(wrap, '', '');
                    els.input.focus();
                    openCombo(wrap, '');
                });
            }
        });

        portal.addEventListener('mousedown', function (e) { e.preventDefault(); });
        portal.addEventListener('click', function (e) {
            var btn = e.target.closest('.ga-combo-opt');
            if (!btn || !activeCombo) return;
            var idx = parseInt(btn.getAttribute('data-opt-idx'), 10);
            var picked = renderedOpts[idx];
            if (!picked) return;
            applyValue(activeCombo, picked.code, picked.code ? picked.label : '');
            closeCombo(false);
        });

        document.addEventListener('mousedown', function (e) {
            if (!activeCombo) return;
            if (portal.contains(e.target) || activeCombo.contains(e.target)) return;
            closeCombo(true);
        });
        window.addEventListener('resize', function () { if (activeCombo && !portal.hidden) positionPortal(activeCombo); }, { passive: true });
        window.addEventListener('scroll', function () { if (activeCombo && !portal.hidden) positionPortal(activeCombo); }, true);
    }

    /* 3. 单条指派与批量指派异步提交（自动同步本地统计库后刷新视图） */
    async function postJson(url, payload) {
        var resp = await fetch(url, {
            method: 'POST',
            credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload)
        });
        var data = {};
        try { data = await resp.json(); } catch (_e) {}
        if (!resp.ok || data.ok === false) {
            throw new Error(data.error || ('保存失败 ' + resp.status));
        }
        return data;
    }

    document.querySelectorAll('form.ga-inline-assign').forEach(function (form) {
        form.addEventListener('submit', async function (ev) {
            ev.preventDefault();
            var btn = form.querySelector('button[type="submit"]');
            var roomId = (form.querySelector('input[name="room_id"]') || {}).value || '';
            var targetCode = (form.querySelector('input[name="target_code"]') || {}).value || '';
            var status = (form.querySelector('input[name="status"]') || {}).value || 'assigned';
            setBtnLoading(btn, true);
            try {
                await postJson("/api/group-assignments/assign", {
                    room_id: roomId,
                    target_code: targetCode,
                    status: status
                });
                toast('success', '客户群归属已保存');
                window.location.reload();
            } catch (err) {
                toast('error', err.message || '保存失败');
                setBtnLoading(btn, false);
            }
        });
    });

    var batchForm = document.getElementById('batch-form');
    if (batchForm) {
        batchForm.addEventListener('submit', async function (ev) {
            ev.preventDefault();
            var roomIds = Array.from(document.querySelectorAll('.grp-chk:checked')).map(function (c) { return c.value; });
            if (!roomIds.length) {
                toast('warning', '请先选择至少一个客户群');
                return;
            }
            var btn = batchForm.querySelector('button[type="submit"]');
            var targetCode = (batchForm.querySelector('input[name="target_code"]') || {}).value || '';
            var status = (batchForm.querySelector('input[name="status"]') || {}).value || 'assigned';
            var note = (batchForm.querySelector('input[name="note"]') || {}).value || '';
            setBtnLoading(btn, true);
            try {
                var res = await postJson("/api/group-assignments/batch-assign", {
                    room_ids: roomIds,
                    target_code: targetCode,
                    status: status,
                    note: note.trim()
                });
                toast('success', '已批量更新 ' + (res.updated || roomIds.length) + ' 个客户群归属');
                window.location.reload();
            } catch (err) {
                toast('error', err.message || '批量保存失败');
                setBtnLoading(btn, false);
            }
        });
    }

    /* 4. 导入订单群关联弹窗 */
    var impOpen = document.getElementById('ga-import-open-btn');
    var impRoot = document.getElementById('ga-import-modal-root');
    var impClose = document.getElementById('ga-import-close-btn');
    var impCancel = document.getElementById('ga-import-cancel-btn');
    var impDone = document.getElementById('ga-import-done-btn');
    var impForm = document.getElementById('ga-import-form');
    var impFile = document.getElementById('ga-import-file');
    var impSubmit = document.getElementById('ga-import-submit-btn');
    var impResult = document.getElementById('ga-import-result');

    function setImportModalOpen(open) {
        if (!impRoot) return;
        impRoot.hidden = !open;
        if (window.MheroModalLock && typeof window.MheroModalLock.lock === 'function') {
            if (open) window.MheroModalLock.lock();
            else window.MheroModalLock.unlock();
        }
        if (open) {
            if (impForm) impForm.reset();
            if (impResult) { impResult.hidden = true; impResult.textContent = ''; }
            if (impSubmit) { impSubmit.hidden = false; setBtnLoading(impSubmit, false); }
            if (impDone) impDone.hidden = true;
            if (impFile) impFile.focus();
        }
    }

    if (impOpen && impRoot) {
        impOpen.addEventListener('click', function () { setImportModalOpen(true); });
        if (impClose) impClose.addEventListener('click', function () { setImportModalOpen(false); });
        if (impCancel) impCancel.addEventListener('click', function () { setImportModalOpen(false); });
        if (impDone) impDone.addEventListener('click', function () { window.location.reload(); });
        impRoot.addEventListener('click', function (e) {
            if (e.target === impRoot) setImportModalOpen(false);
        });
        document.addEventListener('keydown', function (e) {
            if (e.key === 'Escape' && !impRoot.hidden) setImportModalOpen(false);
        });
    }

    if (impForm && impFile) {
        impForm.addEventListener('submit', async function (ev) {
            ev.preventDefault();
            var file = impFile.files && impFile.files[0];
            if (!file) {
                toast('warning', '请先选择需要导入的文件');
                return;
            }
            var fd = new FormData();
            fd.append('file', file);
            setBtnLoading(impSubmit, true);
            try {
                var resp = await fetch('/api/group-assignments/import-order-links', {
                    method: 'POST',
                    credentials: 'same-origin',
                    body: fd
                });
                var data = {};
                try { data = await resp.json(); } catch (_e) {}
                if (!resp.ok || data.ok === false) {
                    throw new Error(data.error || ('导入失败 ' + resp.status));
                }
                var r = data.result || {};
                if (impResult) {
                    impResult.innerHTML =
                        '<div><strong>导入完成</strong>：共处理 ' + (r.rows_imported || 0) + ' 条有效记录</div>' +
                        '<div>新增群车架号关联：<strong>' + (r.groups_newly_linked_vin || 0) + '</strong> 个（共更新 ' + (r.groups_vin_updated || 0) + ' 个）</div>' +
                        '<div>新增客户用户群关联：<strong>' + (r.owners_newly_linked_group || 0) + '</strong> 人</div>' +
                        '<div>新增客户企微关联：<strong>' + (r.owners_newly_linked_ewid || 0) + '</strong> 人</div>';
                    impResult.hidden = false;
                }
                if (impSubmit) impSubmit.hidden = true;
                if (impDone) impDone.hidden = false;
                toast('success', '订单群关联已导入并完成更新');
            } catch (err) {
                toast('error', err.message || '导入失败');
                setBtnLoading(impSubmit, false);
            }
        });
    }
})();
