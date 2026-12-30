/*
 * vivo智慧生活页签 —— 慧尖 × vivohomebridge
 *
 * 只调用加载项自己的 /api/vivo/ 助手（nginx 反代到 vivo_home_agent），
 * 不直接碰 HA Core，也不在浏览器里保存任何凭据/二维码。
 *
 * 本页可完成：只读状态检测、显式开启（风险免责声明）、内置快照安装/同步、
 * 一键添加 vivohomebridge 集成、vivo 智慧生活 App 扫码绑定（每 2s 轮询）、
 * 多选同步设备并保存。所有写操作都要用户再次确认；开启前本页只读。
 *
 * 依赖 huijian.js 提供的全局 INGRESS_BASE / showToast，以及 huawei-life.css
 * 的 oc-* 通用卡片/弹窗样式（脚本按 index.html 顺序加载）。
 */
(function () {
    'use strict';

    var POLL_INTERVAL_MS = 2000;

    var S = {
        status: null,
        loading: false,
        error: null,
        busy: false,           // 根级写操作（启用/清重启提示/绑定启动）
        modal: null,           // null | 'install' | 'sync' | 'add' | 'bind'
        modalBusy: false,
        cancelling: false,
        modalError: null,
        installConfirm: false,
        syncConfirm: false,
        addConfirm: false,
        // 绑定/设备选择流程（options/*）
        flowId: null,
        flowEntryId: null,
        flowState: '',         // '' | 'qr' | 'select'
        flowStepId: '',
        selectionKey: '',
        qrDataUrl: '',
        qrAvailable: false,
        options: [],
        selected: new Set(),
        filter: '',
        pollError: '',
        pollGen: 0,            // 轮询代际：关闭/保存/重开都自增，旧响应一律作废
        pollTimer: null,
        lastFocus: null,
        _modalSig: '',
        _modalShown: false,
        saveNotice: null,      // 最近一次保存的可操作结果：部分成功/尚未确认
        initialized: false,
    };
    var _refreshPromise = null;

    // 每个预算都高于后端该请求串行上游调用的合法最坏耗时，且严格低于
    // nginx /api/vivo/ 的 150 秒读取超时。改后端超时或 nginx 时要同步。
    var TIMEOUTS = {
        status: 60000,
        optionsStart: 90000,
        poll: 25000,
        save: 90000,
        cancel: 20000,
        install: 60000,
        sync: 60000,
        integrationAdd: 90000,
        enabled: 15000,
        restartAck: 20000,
    };

    // ------------------------------------------------------------------ 小工具

    function esc(value) {
        return String(value == null ? '' : value).replace(/[&<>"']/g, function (ch) {
            return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch];
        });
    }

    function toast(message, type) {
        if (typeof showToast === 'function') {
            showToast(message, type || 'ok');
        } else if (typeof console !== 'undefined') {
            console.log('[vivo-life]', message);
        }
    }

    function apiBase() {
        try {
            return INGRESS_BASE + 'api/vivo/';
        } catch (e) {
            return window.location.pathname.replace(/\/[^/]*$/, '/') + 'api/vivo/';
        }
    }

    async function request(path, options) {
        options = options || {};
        var controller = new AbortController();
        var timer = setTimeout(function () { controller.abort(); }, options.timeout || 30000);
        var headers = { 'X-Huijian-UI': '1' };
        var init = { method: options.method || 'GET', cache: 'no-store', signal: controller.signal, headers: headers };
        if (options.body) {
            headers['Content-Type'] = 'application/json';
            init.body = JSON.stringify(options.body);
        }
        try {
            var response = await fetch(apiBase() + path, init);
            // 2xx 也必须成功解析为 JSON 对象且带 ok:true；反代/SSO/维护页的
            // 200 HTML、空响应或不完整 JSON 都不能被当成成功。
            var data = null;
            var parseError = null;
            try { data = await response.json(); } catch (e) { parseError = e; }
            // 解析期间被 abort 时仍按超时处理，不要伪装成协议错误。
            if (parseError && parseError.name === 'AbortError') throw parseError;
            if (!response.ok) {
                var message = (data && (data.error || data.message)) || ('请求失败（HTTP ' + response.status + '）');
                var error = new Error(message);
                error.status = response.status;
                error.code = data && data.code;
                if (data && Array.isArray(data.selected)) error.selected = data.selected;
                if (data && Array.isArray(data.missing)) error.missing = data.missing;
                if (data && typeof data.selected_count === 'number') error.selected_count = data.selected_count;
                if (data && typeof data.missing_count === 'number') error.missing_count = data.missing_count;
                if (data && typeof data.requested_count === 'number') error.requested_count = data.requested_count;
                throw error;
            }
            if (!parseError && data && typeof data === 'object' && !Array.isArray(data) && data.ok === false) {
                // 代理把业务错误包成 2xx 时仍要按业务错误抛出，而不是协议错误。
                var businessError = apiErrorFromResult(data);
                businessError.status = response.status;
                if (Array.isArray(data.selected)) businessError.selected = data.selected;
                if (Array.isArray(data.missing)) businessError.missing = data.missing;
                if (typeof data.selected_count === 'number') businessError.selected_count = data.selected_count;
                if (typeof data.missing_count === 'number') businessError.missing_count = data.missing_count;
                if (typeof data.requested_count === 'number') businessError.requested_count = data.requested_count;
                throw businessError;
            }
            if (parseError || data === null || typeof data !== 'object' || Array.isArray(data) || data.ok !== true) {
                var protocolError = new Error(
                    '助手返回了无法识别的响应（HTTP ' + response.status +
                    '，不是预期的 JSON 契约）；可能被登录页或代理页面拦截，请刷新重试'
                );
                protocolError.status = response.status;
                protocolError.code = 'invalid_response';
                throw protocolError;
            }
            return data;
        } catch (e) {
            if (e && e.name === 'AbortError') {
                throw new Error('请求超时，请稍后再试');
            }
            throw e;
        } finally {
            clearTimeout(timer);
        }
    }

    function apiErrorFromResult(result) {
        var error = new Error((result && (result.error || result.message)) || '操作失败，请重试');
        error.code = result && result.code;
        return error;
    }

    function safeQrUrl(url) {
        var value = String(url == null ? '' : url);
        return /^data:image\/[a-zA-Z0-9.+-]+;base64,/.test(value) ? value : '';
    }

    function restartNoticeText(pending) {
        if (!pending) return '';
        if (pending === true) return 'vivohomebridge 已安装或同步，需要完整重启 Home Assistant 才能加载新代码。';
        if (typeof pending === 'string') return pending;
        var version = pending.version ? (' v' + pending.version) : '';
        var action = pending.action === 'install' ? '已安装 vivohomebridge' : '已同步 vivohomebridge 内置快照';
        return action + version + '，需要完整重启 Home Assistant 才能加载新代码。';
    }

    function entriesOf() {
        return (S.status && S.status.bridge && S.status.bridge.entries) || [];
    }

    function entryById(id) {
        var entries = entriesOf();
        for (var i = 0; i < entries.length; i++) {
            if (entries[i] && entries[i].entry_id === id) return entries[i];
        }
        return null;
    }

    // single_config_entry 上游通常只有 1 个条目；多个时取第一个未禁用的。
    function activeEntry() {
        var entries = entriesOf();
        for (var i = 0; i < entries.length; i++) {
            if (entries[i] && !entries[i].disabled) return entries[i];
        }
        return entries[0] || null;
    }

    function hasValidQr() {
        return !!(S.qrAvailable && safeQrUrl(S.qrDataUrl));
    }

    function optionMatchesFilter(opt) {
        var q = String(S.filter || '').trim().toLowerCase();
        if (!q) return true;
        return (String(opt.label || '') + ' ' + String(opt.value || '')).toLowerCase().indexOf(q) >= 0;
    }

    function filteredOptions() {
        return (S.options || []).filter(optionMatchesFilter);
    }

    // ------------------------------------------------------------------ 数据

    async function refreshOnce() {
        S.loading = true;
        S.error = null;
        render();
        try {
            var status = await request('status', { timeout: TIMEOUTS.status });
            if (!status || status.ok === false) throw apiErrorFromResult(status);
            S.status = status;
        } catch (e) {
            S.error = e.message || String(e);
        } finally {
            S.loading = false;
            render();
        }
    }

    // 并发刷新的去重/续跑：refresh() 共享同一轮 Promise；写操作完成后用
    // refreshAfterWrite() 等旧的一轮结束再强制跑新一轮，避免旧的延迟响应把
    // 写后的新状态覆盖回去（三平台此前审计过的根因，这里沿用同一语义）。
    function refresh() {
        if (!_refreshPromise) {
            _refreshPromise = refreshOnce().finally(function () { _refreshPromise = null; });
        }
        return _refreshPromise;
    }

    function refreshAfterWrite() {
        var pending = _refreshPromise;
        if (!pending) return refresh();
        return pending.then(function () { return refresh(); }, function () { return refresh(); });
    }

    async function setEnabled(want) {
        if (S.busy) return;
        S.busy = true;
        render();
        try {
            await request('enabled', { method: 'POST', body: { enabled: !!want }, timeout: TIMEOUTS.enabled });
            toast(want ? '已开启「vivo智慧生活」' : '已关闭「vivo智慧生活」', 'ok');
        } catch (e) {
            toast(e.message || String(e), 'err');
        } finally {
            S.busy = false;
            await refreshAfterWrite();
        }
    }

    async function ackRestart() {
        if (S.busy) return;
        S.busy = true;
        render();
        try {
            await request('restart/ack', { method: 'POST', body: {}, timeout: TIMEOUTS.restartAck });
            await refreshAfterWrite();
            toast('已清除重启提示；请确认 HA 已完整重启并加载新版本', 'ok');
        } catch (e) {
            toast(e.message || String(e), 'err');
        } finally {
            S.busy = false;
            render();
        }
    }

    // ------------------------------------------------------------------ 绑定流程

    function stopPoll() {
        S.pollGen += 1;
        if (S.pollTimer) {
            clearTimeout(S.pollTimer);
            S.pollTimer = null;
        }
    }

    function schedulePoll(gen) {
        if (gen !== S.pollGen) return;
        if (S.pollTimer) clearTimeout(S.pollTimer);
        S.pollTimer = setTimeout(function () {
            S.pollTimer = null;
            pollFlow(gen);
        }, POLL_INTERVAL_MS);
    }

    function beginPoll() {
        stopPoll();
        schedulePoll(S.pollGen);
    }

    function clearFlowState() {
        stopPoll();
        S.flowId = null;
        S.flowState = '';
        S.flowStepId = '';
        S.selectionKey = '';
        S.qrDataUrl = '';
        S.qrAvailable = false;
        S.options = [];
        S.selected = new Set();
        S.filter = '';
        S.pollError = '';
    }

    function applyFlowState(result) {
        if (result.flow_id) S.flowId = result.flow_id;
        if (result.entry_id) S.flowEntryId = result.entry_id;
        if (result.state === 'select') {
            S.flowState = 'select';
            S.flowStepId = result.step_id || '';
            S.selectionKey = result.selection_key || '';
            S.qrDataUrl = '';
            S.qrAvailable = false;
            var opts = Array.isArray(result.options) ? result.options : [];
            S.options = opts.map(function (item) {
                var value = item && item.value != null ? String(item.value) : '';
                var label = item && item.label != null ? String(item.label) : value;
                return { value: value, label: label };
            }).filter(function (item) { return item.value !== ''; });
            var allowed = {};
            S.options.forEach(function (item) { allowed[item.value] = true; });
            var chosen = Array.isArray(result.selected) ? result.selected : [];
            S.selected = new Set();
            chosen.forEach(function (id) {
                var value = String(id);
                if (allowed[value]) S.selected.add(value);
            });
            S.pollError = '';
            S.filter = '';
            stopPoll();
        } else {
            // 'qr' 以及尚无二维码的 'progress' 都按等待手机确认处理。
            S.flowState = 'qr';
            S.flowStepId = result.step_id || '';
            if (typeof result.qr_data_url === 'string') S.qrDataUrl = result.qr_data_url;
            if (typeof result.qr_available === 'boolean') S.qrAvailable = result.qr_available;
        }
    }

    function handleFlowExpired(e) {
        var entryId = S.flowEntryId || (activeEntry() && activeEntry().entry_id) || null;
        clearFlowState();
        S.flowId = null;
        S.flowEntryId = entryId;
        S.modal = 'bind';
        S.modalBusy = false;
        S.busy = false;
        S.modalError = ((e && e.message) || '绑定流程已过期') +
            '。旧二维码与临时流程已清除，请点「重新获取二维码」重新开始。';
        renderModal(true);
        render();
    }

    async function pollFlow(gen) {
        if (gen !== S.pollGen) return;
        if (S.modal !== 'bind' || !S.flowId || S.flowState === 'select' || S.modalBusy) return;
        var flowId = S.flowId;
        try {
            var result = await request('options/poll?flow_id=' + encodeURIComponent(flowId), {
                timeout: TIMEOUTS.poll,
            });
            if (gen !== S.pollGen || S.modal !== 'bind' || S.flowId !== flowId) return;
            if (!result || result.ok === false) throw apiErrorFromResult(result);
            S.pollError = '';
            applyFlowState(result);
            // select 时 applyFlowState 会 stopPoll() 并自增代际；因此这里用
            // flowId 确认仍是同一轮流程后照常渲染（新的代际不会再排下一次 poll）。
            if (S.modal !== 'bind' || S.flowId !== flowId) return;
            renderModal();                    // 状态/二维码没变时签名相同，不重建 DOM
            if (S.flowState === 'select') return;
            if (gen === S.pollGen) schedulePoll(gen);
        } catch (e) {
            if (gen !== S.pollGen || S.modal !== 'bind') return;
            var fatalPoll = {
                flow_expired: true,
                vivo_network_error: true,
                flow_network_error: true,
                flow_aborted: true,
                bridge_disabled: true,
                integration_not_ready: true,
                options_flow_failed: true
            };
            if (e && fatalPoll[e.code]) {
                // 流程已终止或处于错误表单，再轮询同一 flow 只会永远失败。
                // 清掉本地 flow 并给「重新获取二维码」；短暂 HA 不可达
                // （options_poll_failed）才继续每 2 秒重试。
                handleFlowExpired(e);
                return;
            }
            S.pollError = '查询绑定状态失败：' + (e.message || String(e)) + '，正在重试…';
            renderModal();
            schedulePoll(gen);
        }
    }

    async function startBind(entry) {
        if (S.busy || S.modalBusy || (S.modal && S.modal !== 'bind')) return;
        if (!S.status || !S.status.enabled) {
            toast('请先开启「vivo智慧生活」', 'warn');
            return;
        }
        if (!entry || !entry.entry_id) {
            toast('没有可用的 vivohomebridge 集成条目', 'warn');
            return;
        }
        if (!S.modal) S.lastFocus = document.activeElement;
        S.saveNotice = null;
        clearFlowState();
        S.modal = 'bind';
        S.flowEntryId = entry.entry_id;
        S.modalError = null;
        S.modalBusy = true;
        S.busy = true;
        render();
        renderModal(true);
        try {
            var result = await request('options/start', {
                method: 'POST',
                body: { entry_id: entry.entry_id, fresh: true },
                timeout: TIMEOUTS.optionsStart,
            });
            if (!result || result.ok === false) throw apiErrorFromResult(result);
            if (!result.flow_id) throw new Error('未返回绑定流程 ID，请重试');
            S.flowEntryId = result.entry_id || entry.entry_id;
            S.modal = 'bind';
            S.modalBusy = false;
            S.busy = false;
            applyFlowState(result);
            render();
            renderModal(true);
            if (S.flowState === 'select') {
                stopPoll();
            } else {
                beginPoll();
            }
        } catch (e) {
            S.modalBusy = false;
            S.busy = false;
            S.modal = 'bind';
            S.modalError = (e.message || String(e)) +
                (e && e.code === 'flow_expired' ? '。旧二维码已失效，请点「重新获取二维码」重新开始。' : '');
            render();
            renderModal(true);
        }
    }

    async function retryBind() {
        if (S.busy || S.modalBusy) return;
        var entry = S.flowEntryId ? entryById(S.flowEntryId) : null;
        if (!entry) entry = activeEntry();
        if (!entry) {
            S.modalError = '找不到可用的 vivohomebridge 集成条目，请刷新后重试。';
            renderModal(true);
            return;
        }
        await startBind(entry);
    }

    // 取消/关闭必须等 options/cancel 成功；失败保留 flow 与弹窗可重试。
    async function closeModal() {
        if (!S.modal || S.modalBusy) return;
        if (S.modal === 'bind' && S.flowId) {
            var flowId = S.flowId;
            var qrFlow = S.flowState !== 'select';
            stopPoll();
            S.cancelling = true;
            S.modalBusy = true;
            S.modalError = null;
            renderModal(true);
            try {
                await request('options/cancel', {
                    method: 'POST',
                    body: { flow_id: flowId },
                    timeout: TIMEOUTS.cancel,
                });
            } catch (e) {
                // 409 flow_expired 说明服务器上已不存在该流程，无需（也无法）再取消。
                if (!e || e.code !== 'flow_expired') {
                    S.modalBusy = false;
                    S.cancelling = false;
                    S.modalError = '取消失败：' + ((e && e.message) || String(e)) +
                        '。绑定流程仍保留，请再次点击「取消」重试。';
                    if (qrFlow && S.flowId === flowId && S.flowState !== 'select') beginPoll();
                    renderModal(true);
                    return;
                }
            }
            S.modalBusy = false;
            S.cancelling = false;
        }
        clearFlowState();
        S.flowEntryId = null;
        S.modal = null;
        S.modalError = null;
        S.installConfirm = false;
        S.syncConfirm = false;
        S.addConfirm = false;
        renderModal(true);
        render();
        if (S.lastFocus && typeof S.lastFocus.focus === 'function') {
            try { S.lastFocus.focus(); } catch (e) { /* ignore */ }
        }
    }

    function openModal(type) {
        if (S.busy || S.modalBusy || S.modal) return;
        if (!S.status || !S.status.enabled) {
            toast('请先开启「vivo智慧生活」', 'warn');
            return;
        }
        var bridge = S.status.bridge || {};
        if (type === 'install' && bridge.vendor_available === false) {
            toast('本次镜像未内置 vivohomebridge 快照', 'warn');
            return;
        }
        if (type === 'add' && bridge.config_flow_ready === false) {
            toast('HA 尚未加载 vivohomebridge 配置流程，请先重启 Home Assistant', 'warn');
            return;
        }
        S.lastFocus = document.activeElement;
        S.modal = type;
        S.modalBusy = false;
        S.cancelling = false;
        S.modalError = null;
        S.installConfirm = false;
        S.syncConfirm = false;
        S.addConfirm = false;
        renderModal(true);
    }

    async function confirmInstall() {
        if (!S.installConfirm || S.modalBusy || S.busy) return;
        S.modalBusy = true;
        S.busy = true;
        S.modalError = null;
        render();
        renderModal(true);
        try {
            var result = await request('install', {
                method: 'POST', body: { confirm: true }, timeout: TIMEOUTS.install,
            });
            if (result && result.ok === false) throw apiErrorFromResult(result);
            S.installConfirm = false;
            S.modal = null;
            toast('已安装 vivohomebridge' + (result && result.version ? ' v' + result.version : '') +
                '，请重启 Home Assistant', 'ok');
            S.modalBusy = false;
            S.busy = false;
            renderModal(true);
            render();
            await refreshAfterWrite();
        } catch (e) {
            S.modalError = e.message || String(e);
            S.modalBusy = false;
            S.busy = false;
            renderModal(true);
            render();
        }
    }

    async function confirmSync() {
        if (!S.syncConfirm || S.modalBusy || S.busy) return;
        S.modalBusy = true;
        S.busy = true;
        S.modalError = null;
        render();
        renderModal(true);
        try {
            var result = await request('sync', {
                method: 'POST', body: { confirm: true }, timeout: TIMEOUTS.sync,
            });
            if (result && result.ok === false) throw apiErrorFromResult(result);
            S.syncConfirm = false;
            S.modal = null;
            if (result && result.changed === false) {
                toast('vivohomebridge 已是内置快照版本，无需同步', 'ok');
            } else {
                toast('已同步 vivohomebridge 内置快照' +
                    (result && result.version ? ' v' + result.version : '') +
                    '，请重启 Home Assistant', 'ok');
            }
            S.modalBusy = false;
            S.busy = false;
            renderModal(true);
            render();
            await refreshAfterWrite();
        } catch (e) {
            S.modalError = e.message || String(e);
            S.modalBusy = false;
            S.busy = false;
            renderModal(true);
            render();
        }
    }

    async function confirmAddIntegration() {
        if (!S.addConfirm || S.modalBusy || S.busy) return;
        S.modalBusy = true;
        S.busy = true;
        S.modalError = null;
        render();
        renderModal(true);
        try {
            var result = await request('integration/add', {
                method: 'POST', body: { confirm: true }, timeout: TIMEOUTS.integrationAdd,
            });
            if (result && result.ok === false) throw apiErrorFromResult(result);
            S.addConfirm = false;
            S.modal = null;
            var title = result && result.title ? '（' + result.title + '）' : '';
            toast('已添加 vivohomebridge 集成' + title, 'ok');
            S.modalBusy = false;
            S.busy = false;
            renderModal(true);
            render();
            await refreshAfterWrite();
        } catch (e) {
            S.modalError = e.message || String(e);
            S.modalBusy = false;
            S.busy = false;
            renderModal(true);
            render();
        }
    }

    async function saveBindOptions() {
        if (S.modalBusy || S.modal !== 'bind' || !S.flowId || S.flowState !== 'select') return;
        if (!S.selected.size) return;
        var flowId = S.flowId;
        var entryId = S.flowEntryId || '';
        var ids = Array.from(S.selected);
        stopPoll();                    // 先让所有在飞的旧 poll 失效，避免与 save 并发
        S.modalBusy = true;
        S.busy = true;
        S.modalError = null;
        S.pollError = '';
        render();
        renderModal(true);
        try {
            await request('options/save', {
                method: 'POST',
                body: { flow_id: flowId, entry_id: entryId, entity_ids: ids },
                timeout: TIMEOUTS.save,
            });
            clearFlowState();
            S.flowEntryId = null;
            S.modal = null;
            S.modalBusy = false;
            S.busy = false;
            S.saveNotice = null;
            toast('已保存并同步 ' + ids.length + ' 台设备', 'ok');
            renderModal(true);
            render();
            await refreshAfterWrite();
        } catch (e) {
            S.modalBusy = false;
            S.busy = false;
            if (e && e.code === 'flow_expired') {
                handleFlowExpired(e);
            } else if (e && e.code === 'options_save_incomplete') {
                // flow 已被 HA 消费；已保存的是稳定子集。给出实际/缺失清单，
                // 让用户重新打开选择，而不是误导为重试同一 flow 或等待自动落盘。
                var missing = Array.isArray(e.missing) ? e.missing : [];
                var savedList = Array.isArray(e.selected) ? e.selected : [];
                var missingCount = typeof e.missing_count === 'number'
                    ? e.missing_count : missing.length;
                var savedCount = typeof e.selected_count === 'number'
                    ? e.selected_count : savedList.length;
                clearFlowState();
                S.flowEntryId = null;
                S.modal = null;
                S.modalError = null;
                S.saveNotice = {
                    kind: 'incomplete',
                    selected: savedList,
                    missing: missing,
                    selected_count: savedCount,
                    missing_count: missingCount,
                    message: e.message || '',
                };
                toast('已保存 ' + savedCount + ' 台，' + missingCount + ' 台未成功', 'warn');
                renderModal(true);
                render();
                await refreshAfterWrite();
            } else if (e && e.code === 'options_save_timeout') {
                // flow 已被消费但等待时间内无法确认落盘结果：不能宣称稍后
                // 一定落盘，也不能让用户重提同一 flow。刷新后以磁盘为准。
                S.saveNotice = {
                    kind: 'unconfirmed',
                    message: (e && e.message) || '保存结果尚未确认，请刷新查看当前同步设备',
                };
                clearFlowState();
                S.flowEntryId = null;
                S.modal = null;
                S.modalError = null;
                toast('保存结果尚未确认，请刷新查看当前同步设备', 'warn');
                renderModal(true);
                render();
                await refreshAfterWrite();
            } else {
                S.modalError = e.message || String(e);
                renderModal(true);
                render();
            }
        }
    }

    // ------------------------------------------------------------------ 设备选择（不整弹窗重绘）

    function updateSelectUi() {
        var count = document.getElementById('vivoSelectedCount');
        if (count) count.textContent = String(S.selected.size);
        var btn = document.getElementById('vivoSaveBtn');
        if (btn) {
            btn.disabled = S.modalBusy || S.selected.size === 0;
            btn.textContent = S.modalBusy ? '正在保存并同步…' : ('保存并同步 ' + S.selected.size + ' 台');
        }
    }

    function syncDeviceSelectionUi() {
        var host = document.getElementById('vivoModalRoot');
        var boxes = host && host.querySelectorAll ? host.querySelectorAll('[data-vivo-change="device"]') : [];
        Array.prototype.forEach.call(boxes, function (box) {
            var value = box.getAttribute('data-vivo-value');
            var on = S.selected.has(value);
            box.checked = on;
            var row = box.closest ? box.closest('.vivo-device-row') : null;
            if (row && row.classList) row.classList.toggle('is-selected', on);
        });
        updateSelectUi();
    }

    function applyFilterUi() {
        var host = document.getElementById('vivoModalRoot');
        var rows = host && host.querySelectorAll ? host.querySelectorAll('[data-vivo-row]') : [];
        var matched = {};
        filteredOptions().forEach(function (opt) { matched[opt.value] = true; });
        Array.prototype.forEach.call(rows, function (row) {
            var value = row.getAttribute('data-vivo-row');
            row.hidden = !matched[value];
        });
        var visible = document.getElementById('vivoVisibleCount');
        if (visible) visible.textContent = String(filteredOptions().length);
    }

    function selectAllFiltered() {
        if (S.modalBusy || S.modal !== 'bind' || S.flowState !== 'select') return;
        filteredOptions().forEach(function (opt) { S.selected.add(opt.value); });
        syncDeviceSelectionUi();
    }

    function clearSelected() {
        if (S.modalBusy || S.modal !== 'bind' || S.flowState !== 'select') return;
        S.selected = new Set();
        syncDeviceSelectionUi();
    }

    function updateConfirmButton(action, enabled) {
        var host = document.getElementById('vivoModalRoot');
        if (!host || !host.querySelector) return;
        var btn = host.querySelector('[data-vivo-action="' + action + '"]');
        if (btn) btn.disabled = !enabled || S.modalBusy;
    }

    // ------------------------------------------------------------------ 渲染（根）

    function heroHtml() {
        var s = S.status;
        var pillClass = 'oc-pill-neutral';
        var pillText = '检测中';
        if (s) {
            var bridge = s.bridge || {};
            var entries = bridge.entries || [];
            var active = activeEntry();
            if (s.ha_api_ok === false && !s.ha_version) {
                pillClass = 'oc-pill-warn';
                pillText = 'HA 通信失败';
            } else if (!s.ha_version_ok) {
                pillClass = 'oc-pill-warn';
                pillText = 'HA 版本不支持';
            } else if (!s.enabled) {
                pillClass = 'oc-pill-neutral';
                pillText = '未开启';
            } else if (!bridge.installed) {
                pillClass = 'oc-pill-neutral';
                pillText = '未安装';
            } else if (!entries.length) {
                pillClass = 'oc-pill-warn';
                pillText = '待添加集成';
            } else if (active && active.bound) {
                pillClass = 'oc-pill-ok';
                pillText = '已绑定';
            } else {
                pillClass = 'oc-pill-warn';
                pillText = '未绑定';
            }
        }
        return '' +
            '<div class="card oc-hero">' +
                '<div class="oc-hero-main">' +
                    '<div class="oc-eyebrow">VIVO SMART LIFE · VIVOHOMEBRIDGE</div>' +
                    '<h2 class="oc-title">vivo智慧生活</h2>' +
                    '<p class="oc-sub">把慧尖网关的 HA 设备通过 vivohomebridge 同步到 vivo 智慧生活：开 / 关 / 停 与状态双向同步。</p>' +
                '</div>' +
                '<span class="oc-pill ' + pillClass + '">' + esc(pillText) + '</span>' +
            '</div>';
    }

    function gateHtml() {
        var s = S.status;
        return '' +
            '<div class="card oc-card oc-gate">' +
                '<div class="oc-card-title">当前 Home Assistant 版本暂不支持</div>' +
                '<p class="oc-p">检测到 Home Assistant <b>' + esc(s.ha_version || '未知') + '</b>，' +
                    '本功能要求 <b>' + esc(s.min_ha_version || '未知') + '</b> 或更高（vivohomebridge 对 HA 版本有要求）。</p>' +
                '<p class="oc-p">请先升级 Home Assistant Core，再回到本页。这里不会显示操作入口，也不会写入任何配置。</p>' +
            '</div>';
    }

    function haVersionUnknownHtml() {
        var s = S.status;
        return '' +
            '<div class="card oc-card oc-error">' +
                '<div class="oc-error-title">暂时无法确认 Home Assistant 版本</div>' +
                '<div class="oc-p">读取 HA API 失败' +
                    (s.ha_api_error ? '：' + esc(s.ha_api_error) : '') +
                    '；同时也没有读到本地版本文件。这通常是通信/权限问题，而不是版本过低。</div>' +
                '<p class="oc-p">请确认 Home Assistant 正在运行且加载项可访问其 API，然后重试；' +
                    '这里不会写入任何配置。</p>' +
                '<div class="oc-btnrow">' +
                    '<button class="btn btn-ghost btn-sm" type="button" data-vivo-action="refresh"' +
                        (S.busy || S.loading ? ' disabled' : '') + '>重试读取状态</button>' +
                '</div>' +
            '</div>';
    }

    function heroBannerHtml() {
        if (!S.error) return '';
        return '<div class="card oc-card oc-error">' +
            '<div class="oc-error-title">与助手通信失败</div>' +
            '<div class="oc-p">' + esc(S.error) + '</div>' +
            '<button class="btn btn-ghost btn-sm" type="button" data-vivo-action="refresh">重试</button>' +
            '</div>';
    }

    function disclaimerHtml() {
        var s = S.status;
        return '' +
            '<div class="card oc-card oc-disclaimer">' +
                '<div class="oc-card-head">' +
                    '<div class="oc-card-title">风险说明<span class="oc-tag">' +
                        (s.enabled ? '已开启' : '默认关闭') + '</span></div>' +
                '</div>' +
                '<p class="oc-p">本功能通过第三方 <b>vivohomebridge</b> 集成，把 HA 中的设备同步到 <b>vivo 智慧生活</b>。' +
                    '它使用 vivo 非官方协议/云端接口，未获 vivo 授权，可能需要登录 vivo 云端账号完成绑定，' +
                    '并可能随 vivo 云端或 App 变更而随时失效。</p>' +
                '<ul class="oc-bullets">' +
                    '<li>开启前本页只做只读检测，<b>不会写入任何配置</b>；开启后也需要你逐项确认（安装 / 同步 / 添加集成 / 扫码绑定 / 保存设备）。</li>' +
                    '<li>安装或同步会替换 HA 配置目录中的 <code>custom_components/vivohomebridge</code>，完成后必须重启 Home Assistant。</li>' +
                    '<li>扫码绑定由 vivohomebridge 与 vivo 智慧生活云端完成；本页不保存 vivo 账号、密码或二维码。</li>' +
                    '<li>请自行评估 vivo 账号授权与设备数据出境的合规风险，建议只在自用/测试环境开启。</li>' +
                '</ul>' +
                '<label class="oc-switch-row">' +
                    '<input class="oc-switch-input" type="checkbox" data-vivo-change="enabled"' +
                        (s.enabled ? ' checked' : '') + (S.busy ? ' disabled' : '') + '>' +
                    '<span class="oc-switch-track" aria-hidden="true"></span>' +
                    '<span class="oc-switch-text">我已知悉风险，启用「vivo智慧生活」</span>' +
                '</label>' +
                '<p class="oc-hint">' + (s.enabled
                    ? '关闭只会停止本页的读写；已安装的集成、已绑定的账号与已同步设备不会被删除。'
                    : '开启之前，本页只做只读检测，不会写入任何文件。') + '</p>' +
            '</div>';
    }

    function statusRowHtml(label, valueHtml) {
        return '<div class="oc-kv-row"><span class="oc-k">' + esc(label) + '</span>' +
            '<span class="oc-v">' + valueHtml + '</span></div>';
    }

    function statusCardHtml() {
        var s = S.status;
        var b = s.bridge || {};
        var entries = b.entries || [];
        var active = activeEntry();
        var installed = !!b.installed;
        var integrationText = '未创建';
        if (entries.length) {
            integrationText = active && active.bound ? '已创建 · 已绑定' : '已创建 · 未绑定';
            if (entries.length > 1) integrationText += ' · ' + entries.length + ' 个条目';
        }
        var synced = 0;
        if (active) {
            synced = typeof active.selected_count === 'number'
                ? active.selected_count
                : ((active.selected && active.selected.length) || 0);
        }
        var versionMismatch = !!b.update_available ||
            (!!installed && b.vendor_available === true && b.vendor_matches_installed === false);
        var haError = s.ha_error || s.ha_api_error || '';
        if (!haError && s.ha_api_ok === false) haError = 'HA API 暂时不可用（版本以配置文件为准）';
        return '' +
            '<div class="card oc-card oc-status-card">' +
                '<div class="oc-card-head">' +
                    '<div class="oc-card-title">连接状态</div>' +
                    '<button class="btn btn-ghost btn-sm" type="button" data-vivo-action="refresh"' +
                        (S.busy || S.loading ? ' disabled' : '') + '>刷新</button>' +
                '</div>' +
                '<div class="oc-kv">' +
                    statusRowHtml('Home Assistant',
                        esc(s.ha_version || '未知') +
                        (s.min_ha_version ? '<span class="oc-ok">✓ 满足 ≥ ' + esc(s.min_ha_version) + '</span>' : '')) +
                    statusRowHtml('vivohomebridge', installed
                        ? '已安装 <code>v' + esc(b.version || '?') + '</code>'
                        : '<span class="oc-warn-inline">未安装</span>') +
                    statusRowHtml('集成状态', esc(integrationText)) +
                    statusRowHtml('当前同步设备数', active ? esc(synced) + ' 台' : '—') +
                '</div>' +
                (b.config_flow_error
                    ? '<div class="oc-warn"><b>集成配置流程不可用</b>：' + esc(b.config_flow_error) + '</div>'
                    : '') +
                (haError
                    ? '<div class="oc-warn">读取 HA 状态失败：' + esc(haError) + '</div>'
                    : '') +
                (versionMismatch
                    ? '<div class="oc-warn"><b>内置快照与已安装副本不一致</b>（内置 <b>v' +
                        esc(b.vendor_version || '?') + '</b> / 已安装 <b>v' + esc(b.version || '?') +
                        '</b>；同版本号也可能是补丁差异）。建议同步内置快照，然后重启 Home Assistant。' +
                        '<div class="oc-btnrow">' +
                            (installed
                                ? '<button class="btn btn-primary btn-sm" type="button" data-vivo-action="open-sync"' +
                                    ((S.busy || !s.enabled || b.vendor_available === false) ? ' disabled' : '') +
                                    '>同步内置快照…</button>'
                                : '<span class="oc-muted">请先完成安装。</span>') +
                        '</div></div>'
                    : '') +
                (b.restart_pending
                    ? '<div class="oc-warn"><b>等待重启 Home Assistant</b>：' +
                        esc(restartNoticeText(b.restart_pending)) +
                        '<div class="oc-btnrow"><button class="btn btn-ghost btn-sm" type="button" data-vivo-action="clear-restart"' +
                            ((S.busy || !s.enabled) ? ' disabled' : '') +
                            '>我已重启 HA，清除提示</button></div></div>'
                    : '') +
            '</div>';
    }

    function installCardHtml() {
        var b = (S.status && S.status.bridge) || {};
        var vendor = b.vendor_available !== false;
        return '' +
            '<div class="card oc-card">' +
                '<div class="oc-card-title">第一步 · 安装 vivohomebridge</div>' +
                '<p class="oc-p">没有检测到 <code>custom_components/vivohomebridge</code>。' +
                    'vivohomebridge 是第三方桥接集成，负责与 vivo 智慧生活通信，安装后才能添加集成并扫码绑定。</p>' +
                '<p class="oc-p">使用加载项<b>内置官方快照</b>（上游 Apache-2.0，<b>v' + esc(b.vendor_version || '?') + '</b>）' +
                    '一键复制到 HA 配置目录；安装过程不会修改加载项自身代码。</p>' +
                (vendor
                    ? ''
                    : '<div class="oc-warn">本次镜像未内置 vivohomebridge 快照，无法一键安装；请改用 HACS 或手动安装。</div>') +
                '<div class="oc-btnrow">' +
                    '<button class="btn btn-primary btn-sm" type="button" data-vivo-action="open-install"' +
                        ((S.busy || !vendor) ? ' disabled' : '') + '>从内置快照安装…</button>' +
                '</div>' +
                '<p class="oc-hint">安装后需要<b>重启 Home Assistant</b>；重启后刷新本页，会出现「添加 vivohomebridge 集成」按钮，' +
                    '再用 vivo 智慧生活 App 扫码绑定。</p>' +
            '</div>';
    }

    function addCardHtml() {
        var b = (S.status && S.status.bridge) || {};
        var ready = b.config_flow_ready !== false;
        return '' +
            '<div class="card oc-card">' +
                '<div class="oc-card-title">第二步 · 添加 vivohomebridge 集成</div>' +
                '<p class="oc-p">vivohomebridge 已安装，但还没有集成条目。添加后 HA 会创建一条 vivohomebridge 集成，' +
                    '再由你在本页扫码绑定 vivo 智慧生活并选择同步设备。</p>' +
                (!ready
                    ? '<div class="oc-warn"><b>HA 尚未加载 vivohomebridge 的配置流程</b>' +
                        (b.config_flow_error ? '：' + esc(b.config_flow_error) : '') +
                        '。请先完整重启 Home Assistant，再刷新本页。</div>'
                    : (b.config_flow_error
                        ? '<div class="oc-warn">' + esc(b.config_flow_error) + '</div>'
                        : '')) +
                '<div class="oc-btnrow">' +
                    '<button class="btn btn-primary btn-sm" type="button" data-vivo-action="open-add"' +
                        ((S.busy || !ready) ? ' disabled' : '') + '>添加 vivohomebridge 集成…</button>' +
                '</div>' +
                '<p class="oc-hint">添加前会再次弹出确认框，需要勾选「我已知悉风险并同意添加」。</p>' +
            '</div>';
    }

    function bindCardHtml() {
        var entries = entriesOf();
        var entry = activeEntry();
        if (!entry) return '';
        var bound = !!entry.bound;
        var selected = Array.isArray(entry.selected) ? entry.selected : [];
        var count = typeof entry.selected_count === 'number' ? entry.selected_count : selected.length;
        var shown = selected.slice(0, 12);
        var chips = shown.map(function (item) {
            var entityId = (item && item.entity_id) || '';
            var name = (item && (item.name || item.entity_id)) || '';
            return '<span class="oc-chip" title="' + esc(entityId) + '">' + esc(name) + '</span>';
        }).join('');
        var more = Math.max(0, count - shown.length);
        if (more > 0) chips += '<span class="oc-chip">+' + esc(more) + '</span>';
        return '' +
            '<div class="card oc-card">' +
                '<div class="oc-card-head">' +
                    '<div class="oc-card-title">绑定与设备同步</div>' +
                    '<button class="btn btn-ghost btn-sm" type="button" data-vivo-action="refresh"' +
                        (S.busy || S.loading ? ' disabled' : '') + '>刷新</button>' +
                '</div>' +
                '<div class="oc-kv">' +
                    '<div class="oc-kv-row"><span class="oc-k">集成条目</span><span class="oc-v"><b>' +
                        esc(entry.title || entry.entry_id || 'vivohomebridge') + '</b>' +
                        (entries.length > 1
                            ? '<div class="oc-muted">共 ' + entries.length + ' 个条目，当前使用第一个可用条目</div>'
                            : '') +
                    '</span></div>' +
                    '<div class="oc-kv-row"><span class="oc-k">绑定状态</span><span class="oc-v">' +
                        (bound ? '<span class="oc-ok">已绑定</span>' : '<span class="oc-warn-inline">未绑定</span>') +
                    '</span></div>' +
                    '<div class="oc-kv-row"><span class="oc-k">已同步设备</span><span class="oc-v">' +
                        esc(count) + ' 台</span></div>' +
                '</div>' +
                (entry.disabled
                    ? '<div class="oc-warn">该集成条目在 HA 中处于禁用状态，请先到 HA 集成页面启用它，再回到本页刷新。</div>'
                    : '') +
                (count > 0
                    ? '<div class="vivo-chips"><div class="oc-muted">已同步设备（部分）</div>' +
                        '<div class="oc-chips">' + chips + '</div></div>'
                    : '<p class="oc-hint">当前尚未同步任何设备。' +
                        (bound ? '点「管理同步设备…」选择要暴露给 vivo 智慧生活的设备。' : '请先扫码绑定 vivo 智慧生活。') +
                        '</p>') +
                '<div class="oc-btnrow">' +
                    '<button class="btn btn-primary btn-sm" type="button" data-vivo-action="bind"' +
                        ((S.busy || entry.disabled) ? ' disabled' : '') + '>' +
                        (bound ? '管理同步设备…' : '扫码绑定 vivo 智慧生活…') + '</button>' +
                    '<button class="btn btn-ghost btn-sm" type="button" data-vivo-action="open-integrations">打开 HA 集成页面</button>' +
                '</div>' +
                '<p class="oc-hint">' + (bound
                    ? '「管理同步设备…」会在 vivo 智慧生活端重新选择要同步的 HA 实体（可多选、可搜索）；保存后立即生效。'
                    : '「扫码绑定 vivo 智慧生活…」会向 HA 请求二维码；请用 vivo 智慧生活 App（≥ 6.0）扫码并在手机上确认。') +
                '</p>' +
            '</div>';
    }

    function saveNoticeHtml() {
        var notice = S.saveNotice;
        if (!notice) return '';
        if (notice.kind === 'incomplete') {
            var missing = Array.isArray(notice.missing) ? notice.missing : [];
            var savedCount = typeof notice.selected_count === 'number' ? notice.selected_count : 0;
            var missingCount = typeof notice.missing_count === 'number'
                ? notice.missing_count : missing.length;
            var shown = missing.slice(0, 20);
            var items = shown.map(function (item) {
                var entityId = (item && item.entity_id) || '';
                var name = (item && (item.name || item.entity_id)) || '';
                return '<li><b>' + esc(name) + '</b> <code>' + esc(entityId) + '</code></li>';
            }).join('');
            var more = Math.max(0, missingCount - shown.length);
            if (more > 0) items += '<li class="oc-muted">另有 ' + esc(more) + ' 台未列出…</li>';
            return '' +
                '<div class="card oc-card">' +
                    '<div class="oc-card-title">部分保存成功</div>' +
                    '<div class="oc-warn"><b>已保存 ' + esc(savedCount) + ' 台，' + esc(missingCount) +
                        ' 台未成功</b>：这些设备没有写入 vivohomebridge 的同步配置，可能无法被建模。</div>' +
                    (items
                        ? '<div class="oc-muted">未成功的设备（' + esc(missingCount) + ' 台）：</div>' +
                            '<ul class="oc-bullets">' + items + '</ul>'
                        : '<p class="oc-hint">未返回缺失设备清单；请刷新后查看「已同步设备」确认当前结果。</p>') +
                    '<p class="oc-hint">当前已保存实际成功的子集。请重新打开「管理同步设备…」查看最新可选项并重新选择；' +
                        '重复提交同一流程不会成功。</p>' +
                    '<div class="oc-btnrow">' +
                        '<button class="btn btn-primary btn-sm" type="button" data-vivo-action="reselect">重新选择设备…</button>' +
                        '<button class="btn btn-ghost btn-sm" type="button" data-vivo-action="dismiss-save-notice">知道了</button>' +
                    '</div>' +
                '</div>';
        }
        return '' +
            '<div class="card oc-card">' +
                '<div class="oc-card-title">保存结果尚未确认</div>' +
                '<div class="oc-warn">' + esc(notice.message || '等待时间内没有确认新设备列表写入配置。') + '</div>' +
                '<p class="oc-hint">HA 已接收本次提交，但本页无法确认最终写入结果。' +
                    '请刷新查看当前同步设备；不要重复提交同一流程。</p>' +
                '<div class="oc-btnrow">' +
                    '<button class="btn btn-primary btn-sm" type="button" data-vivo-action="refresh">刷新查看结果</button>' +
                    '<button class="btn btn-ghost btn-sm" type="button" data-vivo-action="dismiss-save-notice">知道了</button>' +
                '</div>' +
            '</div>';
    }

    function render() {
        var root = document.getElementById('vivoRoot');
        if (!root) return;
        var html = heroHtml();
        if (!S.status) {
            if (S.error) {
                html += heroBannerHtml();
            } else {
                html += '<div class="card oc-card"><div class="oc-loading"><span class="oc-spinner"></span>' +
                    '正在检测 vivohomebridge 与 HA 状态…</div></div>';
            }
            root.innerHTML = html;
            return;
        }
        if (S.error) html += heroBannerHtml();
        if (!S.status.ha_version_ok) {
            // HA API 失败且本地版本文件也读不到时，先呈现通信失败/重试，
            // 不能把「读不到版本」谎报成「HA 版本不支持」（审计 P3）。
            var haApiUnknown = S.status.ha_api_ok === false && !S.status.ha_version;
            html += haApiUnknown ? haVersionUnknownHtml() : gateHtml();
            root.innerHTML = html;
            return;
        }
        html += disclaimerHtml();
        html += statusCardHtml();
        html += saveNoticeHtml();
        if (!S.status.enabled) {
            root.innerHTML = html;
            return;
        }
        var bridge = S.status.bridge || {};
        if (!bridge.installed) {
            html += installCardHtml();
            root.innerHTML = html;
            return;
        }
        if (!(bridge.entries || []).length) {
            html += addCardHtml();
            root.innerHTML = html;
            return;
        }
        html += bindCardHtml();
        root.innerHTML = html;
    }

    // ------------------------------------------------------------------ 渲染（弹窗）

    function modalSignature() {
        var parts = [
            S.modal || '',
            S.modalBusy ? '1' : '0',
            S.cancelling ? '1' : '0',
            S.modalError || '',
            S.installConfirm ? '1' : '0',
            S.syncConfirm ? '1' : '0',
            S.addConfirm ? '1' : '0',
        ];
        if (S.modal === 'bind') {
            parts.push(
                S.flowId || '',
                S.flowEntryId || '',
                S.flowState || '',
                S.flowStepId || '',
                S.selectionKey || '',
                S.qrDataUrl || '',
                S.qrAvailable ? '1' : '0',
                S.pollError || '',
                String(S.options.length),
                String(S.selected.size),
                S.filter || ''
            );
        }
        return parts.join('|');
    }

    function selectBodyHtml() {
        var busy = S.modalBusy;
        var opts = S.options || [];
        var listHtml = opts.map(function (opt) {
            var on = S.selected.has(opt.value);
            var hay = (String(opt.label || '') + ' ' + String(opt.value || '')).toLowerCase();
            var hidden = !optionMatchesFilter(opt);
            return '' +
                '<label class="oc-device vivo-device-row' + (on ? ' is-selected' : '') + '"' +
                    ' data-vivo-row="' + esc(opt.value) + '" data-vivo-search="' + esc(hay) + '"' +
                    (hidden ? ' hidden' : '') + '>' +
                    '<input class="oc-check" type="checkbox" data-vivo-change="device"' +
                        ' data-vivo-value="' + esc(opt.value) + '"' +
                        (on ? ' checked' : '') + (busy ? ' disabled' : '') + '>' +
                    '<span class="vivo-device-body">' +
                        '<span class="vivo-device-name">' + esc(opt.label || opt.value) + '</span>' +
                        '<span class="vivo-device-meta">' + esc(opt.value) + '</span>' +
                    '</span>' +
                '</label>';
        }).join('');
        return '' +
            '<p class="oc-p">手机已确认绑定。请选择要同步到 vivo 智慧生活的设备（可多选）；' +
                '保存后这组设备会替换当前同步列表。</p>' +
            '<label class="vivo-search-row">' +
                '<input class="oc-select vivo-search-input" id="vivoDeviceSearch" type="search" autocomplete="off"' +
                    ' spellcheck="false" placeholder="搜索设备名称 / 实体 ID" data-vivo-input="search"' +
                    ' value="' + esc(S.filter) + '"' + (busy ? ' disabled' : '') + ' data-autofocus>' +
            '</label>' +
            '<div class="vivo-select-meta">' +
                '<span class="oc-muted">显示 <b id="vivoVisibleCount">' + filteredOptions().length + '</b> / ' +
                    opts.length + ' 项 · 已选 <b id="vivoSelectedCount">' + S.selected.size + '</b> 台</span>' +
                '<span class="vivo-select-actions">' +
                    '<button class="btn btn-ghost btn-sm" type="button" data-vivo-action="select-all"' +
                        (busy ? ' disabled' : '') + '>全选当前筛选</button>' +
                    '<button class="btn btn-ghost btn-sm" type="button" data-vivo-action="clear-select"' +
                        (busy ? ' disabled' : '') + '>清空</button>' +
                '</span>' +
            '</div>' +
            (opts.length
                ? '<div class="vivo-device-list" id="vivoDeviceList" role="group" aria-label="可同步设备">' + listHtml + '</div>'
                : '<div class="oc-empty">vivo 智慧生活端没有返回可同步的设备。请确认 App 中已有网关/设备，' +
                    '或返回 HA 集成页面检查 vivohomebridge 状态。</div>') +
            '<p class="oc-hint">列表由 vivohomebridge 返回，可能有 100+ 项；搜索只过滤显示，不影响已勾选设备。保存前不会写入。</p>';
    }

    function renderModal(force) {
        var host = document.getElementById('vivoModalRoot');
        if (!host) return;
        if (!S.modal) {
            if (S._modalShown) {
                host.hidden = true;
                host.innerHTML = '';
                document.body.classList.remove('oc-modal-open');
                S._modalSig = '';
                S._modalShown = false;
            }
            return;
        }
        var sig = modalSignature();
        if (!force && sig === S._modalSig && S._modalShown) return;

        var busy = S.modalBusy;
        var title = '';
        var body = '';
        var footer = '';
        var errorHtml = S.modalError ? '<div class="oc-warn">' + esc(S.modalError) + '</div>' : '';
        var pollHtml = S.pollError ? '<div class="oc-warn">' + esc(S.pollError) + '</div>' : '';
        var closeBtn = '<button class="btn btn-ghost btn-sm" type="button" data-vivo-action="close-modal"' +
            (busy ? ' disabled' : '') + '>' + (S.cancelling ? '正在取消…' : '取消') + '</button>';

        if (S.modal === 'install') {
            var ib = (S.status && S.status.bridge) || {};
            title = '安装 vivohomebridge（内置快照）';
            body = '' +
                '<p class="oc-p">将从加载项内置的上游官方快照（Apache-2.0，<b>v' + esc(ib.vendor_version || '?') +
                    '</b>）复制到 <code>/config/custom_components/vivohomebridge/</code>。</p>' +
                '<ul class="oc-bullets">' +
                    '<li>这是第三方非官方集成，通过 vivo 智慧生活云端/账号完成绑定，未获 vivo 官方授权，可能随云端或 App 变更而失效。</li>' +
                    '<li>若目标目录已有完整安装，<b>不会覆盖</b>；如需更新请使用「同步」。</li>' +
                    '<li>复制完成后必须<b>重启 Home Assistant</b> 才会加载；重启后再回到本页添加集成并扫码绑定。</li>' +
                '</ul>' +
                '<label class="oc-check-row"><input type="checkbox" data-vivo-change="install-confirm"' +
                    (S.installConfirm ? ' checked' : '') + (busy ? ' disabled' : '') + '>' +
                    '<span>我已确认要安装到 HA 配置目录，并知道需要重启 Home Assistant</span></label>' +
                errorHtml +
                (busy ? '<div class="oc-loading"><span class="oc-spinner"></span>正在复制 vivohomebridge 快照…</div>' : '');
            footer = closeBtn +
                '<button class="btn btn-primary btn-sm" type="button" data-vivo-action="confirm-install"' +
                ((busy || !S.installConfirm) ? ' disabled' : '') + '>' +
                (busy ? '安装中…' : '确认安装') + '</button>';
        } else if (S.modal === 'sync') {
            var sb = (S.status && S.status.bridge) || {};
            title = '同步 vivohomebridge 内置快照';
            body = '' +
                '<p class="oc-p">将把加载项内置的 vivohomebridge 上游快照（<b>v' + esc(sb.vendor_version || '?') + '</b>）' +
                    '同步到已安装副本（<code>/config/custom_components/vivohomebridge/</code>，当前 v' +
                    esc(sb.version || '?') + '）。</p>' +
                '<ul class="oc-bullets">' +
                    '<li>会替换 <b>custom_components/vivohomebridge</b> 的代码为内置快照（含同版本补丁差异）。</li>' +
                    '<li><b>不会动</b> HA 集成条目、vivo 账号绑定、已同步设备列表与 <code>.storage</code> 数据。</li>' +
                    '<li>覆盖前会备份已安装代码；旧代码仍在内存中，<b>完成后必须重启 Home Assistant</b>。</li>' +
                '</ul>' +
                '<label class="oc-check-row"><input type="checkbox" data-vivo-change="sync-confirm"' +
                    (S.syncConfirm ? ' checked' : '') + (busy ? ' disabled' : '') + '>' +
                    '<span>我已确认要把内置 vivohomebridge 快照同步到 HA 配置目录，并会重启 Home Assistant</span></label>' +
                errorHtml +
                (busy ? '<div class="oc-loading"><span class="oc-spinner"></span>正在备份并同步 vivohomebridge…</div>' : '');
            footer = closeBtn +
                '<button class="btn btn-primary btn-sm" type="button" data-vivo-action="confirm-sync"' +
                ((busy || !S.syncConfirm) ? ' disabled' : '') + '>' +
                (busy ? '同步中…' : '确认同步') + '</button>';
        } else if (S.modal === 'add') {
            title = '添加 vivohomebridge 集成';
            body = '' +
                '<p class="oc-p">将通过 Home Assistant 配置流程创建一条 <b>vivohomebridge</b> 集成条目' +
                    '（无需去 HA 设置页搜索）。</p>' +
                '<ul class="oc-bullets">' +
                    '<li>该集成是第三方非官方桥接，会把所选 HA 设备暴露给 vivo 智慧生活；绑定过程可能需要登录 vivo 云端账号。</li>' +
                    '<li>添加后还需在本页「扫码绑定 vivo 智慧生活…」完成账号绑定，并选择要同步的设备。</li>' +
                    '<li>本页不保存 vivo 账号、密码或二维码内容。</li>' +
                '</ul>' +
                '<label class="oc-check-row"><input type="checkbox" data-vivo-change="add-confirm"' +
                    (S.addConfirm ? ' checked' : '') + (busy ? ' disabled' : '') + '>' +
                    '<span>我已知悉风险并同意添加</span></label>' +
                errorHtml +
                (busy ? '<div class="oc-loading"><span class="oc-spinner"></span>正在调用 HA 配置流程添加 vivohomebridge 集成…</div>' : '');
            footer = closeBtn +
                '<button class="btn btn-primary btn-sm" type="button" data-vivo-action="confirm-add"' +
                ((busy || !S.addConfirm) ? ' disabled' : '') + '>' +
                (busy ? '添加中…' : '确认添加') + '</button>';
        } else if (S.modal === 'bind') {
            if (busy && !S.flowId && !S.flowState) {
                title = '扫码绑定 vivo 智慧生活';
                body = '<div class="oc-loading"><span class="oc-spinner"></span>' +
                    '正在向 Home Assistant 请求绑定流程与二维码…</div>' + errorHtml;
                footer = '<button class="btn btn-ghost btn-sm" type="button" data-vivo-action="close-modal" disabled>取消</button>';
            } else if (!S.flowId) {
                title = '扫码绑定 vivo 智慧生活';
                body = errorHtml +
                    '<p class="oc-p">尚未取得绑定流程。请点「重新获取二维码」重新向 HA 请求二维码。</p>' +
                    '<p class="oc-hint">若仍失败，请到 HA 集成页面确认 vivohomebridge 条目状态，并确认已完整重启 Home Assistant。</p>';
                footer = closeBtn +
                    '<button class="btn btn-primary btn-sm" type="button" data-vivo-action="retry-bind">重新获取二维码</button>';
            } else if (S.flowState === 'select') {
                title = '选择要同步到 vivo 智慧生活的设备';
                body = errorHtml + selectBodyHtml();
                footer = closeBtn +
                    '<button class="btn btn-primary btn-sm" type="button" id="vivoSaveBtn" data-vivo-action="save-options"' +
                    ((busy || !S.selected.size) ? ' disabled' : '') + '>' +
                    (busy ? '正在保存并同步…' : '保存并同步 ' + S.selected.size + ' 台') + '</button>';
            } else {
                title = '扫码绑定 vivo 智慧生活';
                var qrUrl = hasValidQr() ? safeQrUrl(S.qrDataUrl) : '';
                var qrHtml = qrUrl
                    ? '<div class="vivo-qr-wrap">' +
                        '<div class="vivo-qr-box"><img class="vivo-qr-img" src="' + esc(qrUrl) +
                            '" alt="vivo 智慧生活绑定二维码"></div>' +
                        '<p class="oc-hint">用 vivo 智慧生活 App（≥ 6.0）扫码，并在手机上确认绑定。</p>' +
                    '</div>'
                    : '<div class="oc-warn">未能取得可用二维码（' +
                        esc(S.qrAvailable ? '二维码数据无效或已过期' : '二维码暂未就绪或已过期') +
                        '）。请点「重新获取二维码」重试；若手机已扫码，请稍候本页会自动进入设备选择。</div>';
                body = qrHtml + errorHtml + pollHtml +
                    '<p class="oc-p">打开手机上的 <b>vivo 智慧生活 App（≥ 6.0）</b>，选择扫码/添加设备并扫描上方二维码；' +
                        '在手机上确认绑定后，<b>本页会自动进入设备选择</b>，无需手动刷新。</p>' +
                    '<p class="oc-hint">正在等待手机确认… 本页每 2 秒自动检查一次绑定进度。' +
                        '二维码过期或流程失效时，请点「重新获取二维码」。</p>' +
                    (S.cancelling
                        ? '<div class="oc-loading"><span class="oc-spinner"></span>正在取消绑定流程…</div>'
                        : '');
                footer = closeBtn;
                if (!hasValidQr()) {
                    footer += '<button class="btn btn-primary btn-sm" type="button" data-vivo-action="retry-bind"' +
                        (busy ? ' disabled' : '') + '>重新获取二维码</button>';
                }
            }
        }

        host.hidden = false;
        host.innerHTML = '' +
            '<div class="oc-modal-mask" data-vivo-action="close-modal"></div>' +
            '<div class="oc-modal-panel" role="dialog" aria-modal="true" aria-labelledby="vivoModalTitle">' +
                '<div class="oc-modal-head">' +
                    '<div class="oc-modal-title" id="vivoModalTitle">' + esc(title) + '</div>' +
                    '<button class="oc-modal-x" type="button" data-vivo-action="close-modal" aria-label="关闭"' +
                        (busy ? ' disabled' : '') + '>×</button>' +
                '</div>' +
                '<div class="oc-modal-body">' + body + '</div>' +
                '<div class="oc-modal-foot">' + footer + '</div>' +
            '</div>';
        document.body.classList.add('oc-modal-open');
        S._modalSig = sig;
        S._modalShown = true;
        if (!busy) {
            var focusTarget = host.querySelector ? host.querySelector('[data-autofocus]') : null;
            if (focusTarget && typeof focusTarget.focus === 'function') {
                try { focusTarget.focus(); } catch (e) { /* ignore */ }
            }
        }
    }

    // ------------------------------------------------------------------ 交互

    function openIntegrations() {
        window.open(window.location.origin + '/config/integrations/dashboard', '_blank', 'noopener');
    }

    function onRootClick(event) {
        var target = event.target.closest ? event.target.closest('[data-vivo-action]') : null;
        if (!target) return;
        var action = target.getAttribute('data-vivo-action');
        if (action === 'refresh') refresh();
        else if (action === 'clear-restart') ackRestart();
        else if (action === 'reselect') startBind(activeEntry());
        else if (action === 'dismiss-save-notice') {
            S.saveNotice = null;
            render();
        }
        else if (action === 'open-install') openModal('install');
        else if (action === 'open-sync') openModal('sync');
        else if (action === 'open-add') openModal('add');
        else if (action === 'bind') startBind(activeEntry());
        else if (action === 'open-integrations') openIntegrations();
    }

    function onRootChange(event) {
        var target = event.target;
        if (!target || !target.getAttribute) return;
        if (target.getAttribute('data-vivo-change') === 'enabled') setEnabled(!!target.checked);
    }

    function onModalClick(event) {
        var target = event.target.closest ? event.target.closest('[data-vivo-action]') : null;
        if (!target) return;
        var action = target.getAttribute('data-vivo-action');
        if (action === 'close-modal') closeModal();
        else if (action === 'confirm-install') confirmInstall();
        else if (action === 'confirm-sync') confirmSync();
        else if (action === 'confirm-add') confirmAddIntegration();
        else if (action === 'save-options') saveBindOptions();
        else if (action === 'select-all') selectAllFiltered();
        else if (action === 'clear-select') clearSelected();
        else if (action === 'retry-bind') retryBind();
    }

    function onModalChange(event) {
        var target = event.target;
        if (!target || !target.getAttribute) return;
        var kind = target.getAttribute('data-vivo-change');
        if (kind === 'install-confirm') {
            S.installConfirm = !!target.checked;
            updateConfirmButton('confirm-install', S.installConfirm);
        } else if (kind === 'sync-confirm') {
            S.syncConfirm = !!target.checked;
            updateConfirmButton('confirm-sync', S.syncConfirm);
        } else if (kind === 'add-confirm') {
            S.addConfirm = !!target.checked;
            updateConfirmButton('confirm-add', S.addConfirm);
        } else if (kind === 'device') {
            if (S.modalBusy || S.modal !== 'bind' || S.flowState !== 'select') return;
            var value = target.getAttribute('data-vivo-value');
            if (!value) return;
            if (target.checked) S.selected.add(value); else S.selected.delete(value);
            var row = target.closest ? target.closest('.vivo-device-row') : null;
            if (row && row.classList) row.classList.toggle('is-selected', !!target.checked);
            updateSelectUi();    // 只更新计数/按钮，不重绘弹窗、不丢滚动位置
        }
    }

    function onModalInput(event) {
        var target = event.target;
        if (!target || !target.getAttribute) return;
        if (target.getAttribute('data-vivo-input') === 'search') {
            S.filter = target.value || '';
            applyFilterUi();     // 只显示/隐藏行，不重绘整弹窗
        }
    }

    // ------------------------------------------------------------------ 启动

    function init() {
        if (S.initialized) return;
        S.initialized = true;
        var host = document.createElement('div');
        host.id = 'vivoModalRoot';
        host.className = 'oc-modal-root';
        host.hidden = true;
        document.body.appendChild(host);
        var root = document.getElementById('vivoRoot');
        if (root) {
            root.addEventListener('click', onRootClick);
            root.addEventListener('change', onRootChange);
        }
        host.addEventListener('click', onModalClick);
        host.addEventListener('change', onModalChange);
        host.addEventListener('input', onModalInput);
        document.addEventListener('keydown', function (event) {
            if (event.key === 'Escape' && S.modal && !S.modalBusy) closeModal();
        });
        // 隐藏页签不在首屏请求 /status；用户切到本页时 switchTab('vivo') 会调用
        // window.VivoLife.refresh()，行为不变（审计 P3 加载优化）。
        var panel = document.getElementById('vivoPanel');
        if (panel && panel.hidden) return;
        refresh();
    }

    window.VivoLife = { init: init, refresh: refresh };

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', init);
    } else {
        init();
    }
})();
