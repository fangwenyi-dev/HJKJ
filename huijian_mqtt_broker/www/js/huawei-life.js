/*
 * 华为智慧生活页签 —— 慧尖开窗器 × OneConnect Bridge
 *
 * 只调用加载项自己的 /api/oneconnect/ 助手（nginx 反代到容器 127.0.0.1:10999），
 * 不直接碰 HA Core，也不在浏览器里保存任何凭据。所有写操作先经用户显式开启
 * （免责声明开关），写入前由助手备份 mapping.yaml。
 *
 * 依赖 huijian.js 提供的全局 INGRESS_BASE / showToast（脚本按此顺序加载）。
 */
(function () {
    'use strict';

    var S = {
        status: null,
        openers: null,
        openersError: null,
        haDevices: null,
        haError: null,
        haSelected: new Set(),
        model: '9MY5',       // 物模型：9MY5 智控窗帘 / 2OY9 杜亚外开窗（虚拟辅服务解锁 H5）
        travelLength: '500', // 2OY9 H5 的 travel.length（毫米，仅用于解锁 H5；非 HA 实体）
        selected: new Set(),
        selectedEntryId: null,
        loading: false,
        error: null,
        busy: false,
        lastResult: null,
        modal: null,          // null | 'save' | 'save-ha' | 'install' | 'pairing' | 'pairing-resend' | 'interface'
        modalBusy: false,
        modalError: null,
        modalResult: null,
        deleteTarget: null,
        installConfirm: false,
        syncConfirm: false,
        integrationFlow: null,
        integrationOptions: [],
        integrationIface: '',
        interfaceFlowId: null,
        interfaceEntryId: null,
        interfaceOptions: [],
        interfaceValue: '',
        justInstalled: false,
        restartNotice: '',
        lastFocus: null,
        initialized: false,
    };
    var _refreshPromise = null;
    // 每个预算都高于后端该请求串行上游调用的合法最坏耗时，且严格低于
    // nginx /api/oneconnect/ 的 180 秒读取超时。改后端超时或 nginx 时要同步。
    var TIMEOUTS = {
        status: 60000,         // 15(/states)+10(/config)+15(handlers) 或 8(WS) ≤ 40s
        openers: 40000,        // 15(/states)+10(/config) = 25s
        haDevices: 70000,      // 25s + 25s(ha_overview) = 50s
        enabled: 25000,        // 10s(/config)
        reload: 150000,        // 10+25(_snapshot)+90(button) = 125s
        mapping: 175000,       // 10+25+90(button)+25(wait)+15(notifications) = 165s
        removeMapping: 175000, // 同上
        restartAck: 10000,
        install: 60000,
        sync: 60000,
        flowStart: 70000,      // 10+15(handlers)+30(POST) = 55s
        flowComplete: 60000,   // 10+30(POST)+2(persist wait) = 42s
        optionsStart: 60000,   // 10+30 = 40s
        optionsSave: 60000,    // 10+30 = 40s
        pairing: 170000,       // 10 + 60(reload) + 1.2 + 9×8(WS 初查+8次重试) + 4 = 147.2s
        cancel: 15000,
    };

    // 待重启标记由助手持久化在 data_dir（status.bridge.restart_pending），
    // 任何浏览器/页签刷新后都能看到，不依赖 localStorage。
    function restartNoticeText(pending) {
        if (!pending) return '';
        var version = pending.version ? (' v' + pending.version) : '';
        var action = pending.action === 'install' ? '已安装 OneConnect Bridge' : '已同步内置 OneConnect Bridge 补丁';
        return action + version + '，需要完整重启 Home Assistant 才能加载新代码。';
    }

    function reloadWarningHtml(result) {
        var warning = result && result.reload && result.reload.warning;
        return warning ? '<div class="oc-warn">' + esc(warning) + '</div>' : '';
    }

    function deleteOutcome(result, target) {
        var warning = result && result.reload && result.reload.warning;
        if (result && result.ok === true) {
            // 兼容旧后端/未来仍以 ok+warning 表示“不确认”的响应；有警告就
            // 不能显示绿色成功。
            if (warning) return { message: warning, type: 'warn' };
            return { message: '已删除映射：' + (target.name || target.key), type: 'ok' };
        }
        return {
            // warning 包含“无法确认删除”的诊断细节；没有 warning 时用后端
            // 明确的可重试 error。两者都没有才落到通用待确认文案。
            message: warning || (result && result.error) || '映射已删除，重载待确认',
            type: 'warn'
        };
    }

    function esc(value) {
        return String(value == null ? '' : value).replace(/[&<>"']/g, function (ch) {
            return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch];
        });
    }

    function toast(message, type) {
        if (typeof showToast === 'function') {
            showToast(message, type || 'ok');
        } else if (typeof console !== 'undefined') {
            console.log('[huawei-life]', message);
        }
    }

    function apiBase() {
        try {
            return INGRESS_BASE + 'api/oneconnect/';
        } catch (e) {
            return window.location.pathname.replace(/\/[^/]*$/, '/') + 'api/oneconnect/';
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
            var data = null;
            var parseFailed = false;
            try {
                data = await response.json();
            } catch (e) {
                // 反代/SSO/维护页可能返回 200 HTML；这时绝不能把解析失败当成
                // 空对象成功。非 2xx 仍走下面的错误分支（可能带 JSON 错误说明）。
                parseFailed = true;
                data = null;
            }
            if (!response.ok) {
                var message = (data && (data.error || data.message)) || ('请求失败（HTTP ' + response.status + '）');
                var error = new Error(message);
                error.status = response.status;
                error.code = data && data.code;
                throw error;
            }
            if (parseFailed || data === null || typeof data !== 'object' ||
                    Array.isArray(data) || typeof data.ok !== 'boolean') {
                var protocolError = new Error(
                    '通信异常：助手返回了无法解析或缺少必要字段的响应（HTTP ' + response.status + '），请检查反向代理/登录会话后重试'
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

    function selectedGateway() {
        var entries = (S.status && S.status.bridge && S.status.bridge.entries) || [];
        for (var i = 0; i < entries.length; i++) {
            if (entries[i].entry_id === S.selectedEntryId) return entries[i];
        }
        return null;
    }

    function canSaveNow() {
        if (S.busy || !S.status || !S.status.enabled || !S.status.ha_version_ok) return false;
        var gateway = selectedGateway();
        if (!gateway || !gateway.mapping_ready || gateway.mapping_error) return false;
        return S.selected.size > 0 && !modelSelectionProblem();
    }

    function openerById(entityId) {
        var items = (S.openers && S.openers.items) || [];
        for (var i = 0; i < items.length; i++) {
            if (items[i].entity_id === entityId) return items[i];
        }
        return null;
    }

    function modelSelectionProblem() {
        return '';
    }

    function modelModels() {
        var models = (S.status && S.status.models) || [];
        if (models.length) return models;
        return [
            { id: '9MY5', label: '智控窗帘', note: '以窗帘暴露 · 华为 HA 专属物模型，控制/位置最稳', verified: true },
            { id: '2OY9', label: '杜亚外开窗', note: '以开窗器 02C 暴露 · 开/关/停 + 位置（虚拟辅服务解锁 H5，实验）', verified: false },
        ];
    }

    function currentModel() {
        var models = modelModels();
        for (var i = 0; i < models.length; i++) {
            if (models[i].id === S.model) return models[i];
        }
        return models[0] || { id: '9MY5', label: '智控窗帘', note: '', verified: true };
    }

    function modelText(model) {
        return model.id + ' ' + model.label;
    }

    function modelOptionsHtml() {
        var models = modelModels();
        var hint = '<div class="oc-hint">多服务 OEM 物模型（2R8R / 2QKP）已下架。2OY9 杜亚外开窗以 02C 开窗器类目暴露：自动补 virtual switch / mode / travel，解锁 H5 控制面板；有对应实体时还会映射 10 档速度/力度与电池电量。9MY5 仍是最稳的帘类兜底。</div>';
        var travelRow = '';
        if (S.model === '2OY9') {
            travelRow = '<label class="oc-select-row oc-travel-row">H5 行程参数' +
                '<input class="oc-select oc-travel-input" type="number" min="1" max="5000" step="1"' +
                ' data-oc-change="travel-length" value="' + esc(S.travelLength) + '"' +
                (S.busy ? ' disabled' : '') + '>' +
                '<span>毫米（仅用于解锁 2OY9 H5 的行程掩码，不是 HA 实体）</span></label>';
        }
        return '' +
            '<div class="oc-model-row" role="radiogroup" aria-label="子设备物模型">' +
                '<span class="oc-model-label">物模型</span>' +
                '<div class="oc-model-opts">' +
                    models.map(function (model) {
                        var active = model.id === S.model;
                        return '' +
                            '<label class="oc-model-opt' + (active ? ' is-active' : '') + '">' +
                                '<input type="radio" name="ocModel" data-oc-change="model" value="' + esc(model.id) + '"' +
                                    (active ? ' checked' : '') + (S.busy ? ' disabled' : '') + '>' +
                                '<span class="oc-model-text"><b>' + esc(modelText(model)) + '</b>' +
                                    '<small>' + esc(model.note || '') + '</small></span>' +
                            '</label>';
                    }).join('') +
                '</div>' +
            '</div>' + travelRow + hint;
    }

    function mappingDeleteButtonsHtml(mapped, deviceName) {
        return (mapped || []).filter(function (m) {
            // 所有已映射子设备都必须可删除：不仅限慧尖 Web 生成的 huijian_*，
            // 也要覆盖 window_opener_5007 这类历史手工 mapping 条目。
            return typeof m.key === 'string' && m.key.length > 0;
        }).map(function (m) {
            return '<button class="oc-link-btn" type="button" data-oc-action="remove-mapping"' +
                ' data-entry-id="' + esc(m.entry_id || '') + '"' +
                ' data-child-key="' + esc(m.key) + '"' +
                ' data-device-name="' + esc(deviceName || '') + '">删除映射</button>';
        }).join('');
    }

    function staleMappingDetails(mapped) {
        // 后端按 entity registry 的稳定身份反查当前 entity_id；id 改过的
        // 绑定会带 mapped_entity_id -> current_entity_id（缺失时为 null）。
        var pairs = [];
        (mapped || []).forEach(function (m) {
            if (!m || !m.stale) return;
            (m.stale_bindings || []).forEach(function (binding) {
                var from = (binding && binding.mapped_entity_id) || '';
                var to = (binding && binding.current_entity_id) || '实体已不存在';
                var text = from + ' → ' + to;
                if (pairs.indexOf(text) < 0) pairs.push(text);
            });
        });
        return pairs;
    }

    function retiredModelsWarningHtml(children) {
        // 2026-12-24：多服务 OEM 物模型 2R8R / 2QKP 已下架；2OY9 重新上线并
        // 通过 virtual switch/mode/travel 解锁 H5（仍为实验模型）。
        // 旧映射不会自动删除（删除会动用户的华为云子设备），这里点名提醒用户手动删。
        var retired = (children || []).filter(function (child) {
            return ['2R8R', '2QKP'].indexOf(child.product_id) >= 0;
        });
        if (!retired.length) return '';
        return '<div class="oc-warn"><b>已下架的 OEM 物模型：</b>' +
            retired.map(function (child) {
                return esc(child.friendly_name || child.key) + '（' + esc(child.product_id) + '）';
            }).join('、') +
            '。这些设备控制不了/参数不对，请点对应设备的「删除映射」，再按 9MY5 或 2OY9 重新接入。</div>';
    }

    // ------------------------------------------------------------------ 数据

    async function refreshOnce() {
        S.loading = true;
        S.error = null;
        render();
        try {
            var status = await request('status', { timeout: TIMEOUTS.status });
            S.status = status;
            // handler 已加载说明 HA 的重启已完成；清掉安装时的瞬时标记，
            // 否则页内"刷新"仍会把"需要重启"钉在文案里直到 F5。
            if (status.bridge && status.bridge.config_flow_ready === true) {
                S.justInstalled = false;
            }
            S.restartNotice = restartNoticeText(status.bridge && status.bridge.restart_pending);
            var models = status.models || [];
            var modelStillThere = models.some(function (m) { return m.id === S.model; });
            if (!modelStillThere) S.model = (models[0] && models[0].id) || '9MY5';
            if (status.enabled && status.ha_version_ok) {
                try {
                    var openers = await request('openers', { timeout: TIMEOUTS.openers });
                    S.openers = openers;
                    S.openersError = null;
                    var selectable = new Set();
                    (openers.items || []).forEach(function (item) {
                        if (!item.mapped || !item.mapped.length) selectable.add(item.entity_id);
                    });
                    Array.from(S.selected).forEach(function (entityId) {
                        if (!selectable.has(entityId)) S.selected.delete(entityId);
                    });
                } catch (e) {
                    S.openers = null;
                    S.openersError = e.message || String(e);
                }
                try {
                    var haDevices = await request('ha_devices', { timeout: TIMEOUTS.haDevices });
                    S.haDevices = haDevices;
                    S.haError = null;
                    var haSelectable = new Set();
                    (haDevices.items || []).forEach(function (item) {
                        if (!item.mapped || !item.mapped.length) haSelectable.add(item.entity_id);
                    });
                    Array.from(S.haSelected).forEach(function (entityId) {
                        if (!haSelectable.has(entityId)) S.haSelected.delete(entityId);
                    });
                } catch (e) {
                    S.haDevices = null;
                    S.haError = e.message || String(e);
                }
            } else {
                S.openers = null;
                S.openersError = null;
                S.selected.clear();
                S.haDevices = null;
                S.haError = null;
                S.haSelected.clear();
            }
            var entries = (status.bridge && status.bridge.entries) || [];
            var stillThere = entries.some(function (entry) { return entry.entry_id === S.selectedEntryId; });
            if (!stillThere) {
                var first = entries.filter(function (entry) { return !entry.disabled; })[0] || entries[0] || null;
                S.selectedEntryId = first ? first.entry_id : null;
            }
        } catch (e) {
            S.error = e.message || String(e);
        } finally {
            S.loading = false;
            render();
        }
    }

    // 并发刷新的去重/续跑：refresh() 共享同一轮 Promise；写操作完成后用
    // refreshAfterWrite() 等旧的一轮结束再强制跑新一轮，避免旧的延迟响应把
    // 写后的新状态覆盖回去。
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
            toast(want ? '已开启「华为智慧生活」' : '已关闭「华为智慧生活」', 'ok');
        } catch (e) {
            toast(e.message || String(e), 'err');
        } finally {
            S.busy = false;
            await refreshAfterWrite();
        }
    }

    async function reloadSelected() {
        if (S.busy) return;
        var gateway = selectedGateway();
        if (!gateway) {
            toast('请先完成父网关配对', 'warn');
            return;
        }
        S.busy = true;
        render();
        try {
            await request('reload', { method: 'POST', body: { entry_id: gateway.entry_id }, timeout: TIMEOUTS.reload });
            // 重载成功后旧的"注册待确认/再试一次"结果卡已经过期；
            // 继续挂着会把上一次失败长期摆在当前网关上方。
            if (S.lastResult && (!S.lastResult.entry_id || S.lastResult.entry_id === gateway.entry_id)) {
                S.lastResult = null;
            }
            toast('已触达「重载子设备配置」；请稍候在华为智慧生活查看', 'ok');
        } catch (e) {
            toast(e.message || String(e), 'err');
        } finally {
            S.busy = false;
            await refreshAfterWrite();
        }
    }

    async function ackRestartNotice() {
        if (S.busy) return;
        S.busy = true;
        render();
        try {
            await request('bridge/restart-ack', { method: 'POST', body: {}, timeout: TIMEOUTS.restartAck });
            await refreshAfterWrite();
            toast('已清除重启提示；请确认 HA 已完整重启并加载新版本', 'ok');
        } catch (e) {
            toast(e.message || String(e), 'err');
        } finally { S.busy = false; render(); }
    }

    async function confirmSave() {
        var gateway = selectedGateway();
        var ids = Array.from(S.selected);
        if (!gateway || !ids.length) return;
        S.busy = true;
        S.modalBusy = true;
        S.modalError = null;
        renderModal();
        try {
            var result = await request('mapping', {
                method: 'POST',
                body: { entry_id: gateway.entry_id, entity_ids: ids, model: S.model,
                        travel_length: S.travelLength },
                timeout: TIMEOUTS.mapping,
            });
            S.lastResult = result;
            S.selected.clear();
            S.modal = 'pairing';
            S.modalResult = result;
            S.modalBusy = false;
            toast(result.ok ? ('已接入 ' + result.added.length + ' 台开窗器') : (result.error || '映射已写入，注册待确认'), result.ok ? 'ok' : 'warn');
            // 状态已切到配对结果，先重绘弹窗再等慢刷新；否则刷新期间仍显示
            // “处理中/请不要关闭”，与成功 toast 矛盾。
            renderModal();
            await refreshAfterWrite();
        } catch (e) {
            S.modalBusy = false;
            S.modalError = e.message || String(e);
            toast(S.modalError, 'err');
        } finally {
            S.busy = false;
            renderModal();
            render();
            updateSelectionUi();
        }
    }

    async function confirmSaveHa() {
        var gateway = selectedGateway();
        var ids = Array.from(S.haSelected);
        if (!gateway || !ids.length) return;
        S.busy = true;
        S.modalBusy = true;
        S.modalError = null;
        renderModal();
        try {
            var result = await request('ha_mapping', {
                method: 'POST',
                body: { entry_id: gateway.entry_id, entity_ids: ids },
                timeout: TIMEOUTS.mapping,
            });
            S.lastResult = result;
            S.haSelected.clear();
            S.modal = 'pairing';
            S.modalResult = result;
            S.modalBusy = false;
            toast(result.ok ? ('已接入 ' + result.added.length + ' 台 HA 设备') : (result.error || '映射已写入，注册待确认'), result.ok ? 'ok' : 'warn');
            renderModal();
            await refreshAfterWrite();
        } catch (e) {
            S.modalBusy = false;
            S.modalError = e.message || String(e);
            toast(S.modalError, 'err');
        } finally {
            S.busy = false;
            renderModal();
            render();
            updateHaSelectionUi();
        }
    }

    async function confirmDelete() {
        var target = S.deleteTarget;
        if (!target || !target.key) return;
        S.busy = true;
        S.modalBusy = true;
        S.modalError = null;
        renderModal();
        try {
            var result = await request('remove_mapping', {
                method: 'POST',
                body: { entry_id: target.entry_id, child_key: target.key },
                timeout: TIMEOUTS.removeMapping,
            });
            // 删除结果也要保留：reload.error / comments_preserved / notifications
            // 是用户在页面刷新后唯一能看到的持久诊断，不能只闪 3 秒 toast。
            S.lastResult = result;
            S.modal = null;
            S.deleteTarget = null;
            S.modalBusy = false;
            S.modalError = null;
            var outcome = deleteOutcome(result, target);
            toast(outcome.message, outcome.type);
            renderModal();
            await refreshAfterWrite();
        } catch (e) {
            S.modalBusy = false;
            S.modalError = e.message || String(e);
            toast(S.modalError, 'err');
        } finally {
            S.busy = false;
            renderModal();
            render();
        }
    }

    async function confirmInstall() {
        if (!S.installConfirm || S.modalBusy) return;
        S.modalBusy = true;
        S.modalError = null;
        renderModal();
        try {
            var result = await request('bridge/install', { method: 'POST', body: { confirm: true }, timeout: TIMEOUTS.install });
            S.installConfirm = false;
            S.justInstalled = true;
            S.modal = null;
            S.modalBusy = false;
            toast('已安装 OneConnect Bridge v' + (result.version || '') + '，请重启 Home Assistant', 'ok');
            renderModal();
            await refreshAfterWrite();
        } catch (e) {
            S.modalBusy = false;
            S.modalError = e.message || String(e);
        } finally {
            S.modalBusy = false;
            renderModal();
            render();
        }
    }

    async function confirmSyncBridge() {
        if (!S.syncConfirm || S.modalBusy) return;
        S.modalBusy = true;
        S.modalError = null;
        renderModal();
        try {
            var result = await request('bridge/sync', { method: 'POST', body: { confirm: true }, timeout: TIMEOUTS.sync });
            S.syncConfirm = false;
            S.modal = null;
            S.modalBusy = false;
            if (result.changed) {
                toast('已同步内置 OneConnect Bridge 补丁 v' + (result.version || '') + '，请重启 Home Assistant', 'ok');
            } else {
                toast('内置 OneConnect Bridge 与已安装副本一致，无需同步', 'ok');
            }
            renderModal();
            await refreshAfterWrite();
        } catch (e) {
            S.modalBusy = false;
            S.modalError = e.message || String(e);
        } finally {
            S.modalBusy = false;
            renderModal();
            render();
        }
    }

    async function openAddIntegration() {
        if (S.busy || S.modalBusy) return;
        S.lastFocus = document.activeElement;
        S.busy = true;
        S.modal = 'add-integration';
        S.modalBusy = true;
        S.modalError = null;
        S.modalResult = null;
        S.integrationFlow = null;
        S.integrationOptions = [];
        S.integrationIface = '';
        render();
        renderModal();
        try {
            var result = await request('integration/flow/start', { method: 'POST', body: {}, timeout: TIMEOUTS.flowStart });
            S.integrationFlow = result.flow_id || '';
            S.integrationOptions = result.options || [];
            S.integrationIface = result.recommended ||
                ((S.integrationOptions[0] && S.integrationOptions[0].value) || '');
        } catch (e) {
            S.modalError = e.message || String(e);
        } finally {
            S.busy = false;
            S.modalBusy = false;
            render();
            renderModal();
        }
    }

    async function confirmAddIntegration() {
        if (S.modalBusy || !S.integrationFlow || !S.integrationIface) return;
        S.modalBusy = true;
        S.modalError = null;
        renderModal();
        try {
            var result = await request('integration/flow/complete', {
                method: 'POST',
                body: { flow_id: S.integrationFlow, interface_ip: S.integrationIface },
                timeout: TIMEOUTS.flowComplete,
            });
            S.integrationFlow = null;
            S.integrationOptions = [];
            S.integrationIface = '';
            S.modal = null;
            S.modalBusy = false;
            toast('已添加 OneConnect Bridge 集成（' + (result.title || result.interface_ip || '') + '），正在等待配对 PIN…', 'ok');
            renderModal();
            await refreshAfterWrite();
            S.modal = 'pairing';
            S.modalError = null;
            S.modalResult = null;
            renderModal();
        } catch (e) {
            S.modalBusy = false;
            S.modalError = e.message || String(e);
        } finally {
            S.modalBusy = false;
            renderModal();
            render();
        }
    }

    // ------------------------------------------------------------------ 渲染

    function heroHtml() {
        var s = S.status;
        var pillClass = 'oc-pill-neutral';
        var pillText = '检测中';
        if (s) {
            if (!s.ha_version_ok) { pillClass = 'oc-pill-warn'; pillText = 'HA 版本不支持'; }
            else if (s.enabled) { pillClass = 'oc-pill-ok'; pillText = '已开启'; }
            else { pillClass = 'oc-pill-neutral'; pillText = '未开启'; }
        }
        return '' +
            '<div class="card oc-hero">' +
                '<div class="oc-hero-main">' +
                    '<div class="oc-eyebrow">HUAWEI SMART LIFE · ONECONNECT BRIDGE</div>' +
                    '<h2 class="oc-title">华为智慧生活</h2>' +
                    '<p class="oc-sub">把慧尖开窗器映射为华为智慧生活里的虚拟设备：开 / 关 / 停 与位置滑块双向同步。</p>' +
                '</div>' +
                '<span class="oc-pill ' + pillClass + '">' + esc(pillText) + '</span>' +
            '</div>';
    }

    function disclaimerHtml() {
        var s = S.status;
        if (!s || !s.ha_version_ok) return '';
        return '' +
            '<div class="card oc-card oc-disclaimer">' +
                '<div class="oc-card-head">' +
                    '<div class="oc-card-title">风险说明<span class="oc-tag">' +
                        (s.enabled ? '已开启' : '默认关闭') + '</span></div>' +
                '</div>' +
                '<p class="oc-p">本功能通过第三方 OneConnect Bridge 集成，把本机开窗器注册为华为智慧生活的虚拟子设备。' +
                    '它使用的是<b>华为非官方私有协议</b>，未获华为授权，可能随华为云端/App 变更而随时失效。</p>' +
                '<ul class="oc-bullets">' +
                    '<li>开启前不会写入任何配置；开启后也仍需你手动勾选设备并确认。</li>' +
                    '<li>映射写入会先备份原 <code>mapping.yaml</code>；已手工写的其他子设备条目会原样保留。</li>' +
                    '<li>父网关配对由 OneConnect Bridge 与华为智慧生活完成，本页不持有华为账号或密码。</li>' +
                    '<li>建议只在自用/测试环境开启；请自行评估华为账号与数据出境的合规风险。</li>' +
                '</ul>' +
                '<label class="oc-switch-row">' +
                    '<input class="oc-switch-input" type="checkbox" data-oc-change="enabled"' +
                        (s.enabled ? ' checked' : '') + (S.busy ? ' disabled' : '') + '>' +
                    '<span class="oc-switch-track" aria-hidden="true"></span>' +
                    '<span class="oc-switch-text">我已知悉风险，启用「华为智慧生活」</span>' +
                '</label>' +
                '<p class="oc-hint">' + (s.enabled
                    ? '关闭只会停止本页的读写；已写入的映射与已注册到华为云的设备不会被删除。'
                    : '开启之前，本页只做只读检测，不会写入任何文件。') + '</p>' +
            '</div>';
    }

    function gateHtml() {
        var s = S.status;
        return '' +
            '<div class="card oc-card oc-gate">' +
                '<div class="oc-card-title">当前 Home Assistant 版本暂不支持</div>' +
                '<p class="oc-p">检测到 Home Assistant <b>' + esc(s.ha_version || '未知') + '</b>，' +
                    '本功能要求 <b>' + esc(s.min_ha_version || '2026.10.0') + '</b> 或更高（OneConnect Bridge 按 2026.10.x 验证）。</p>' +
                '<p class="oc-p">请先升级 Home Assistant Core，再回到本页。这里不会显示操作入口，也不会写入任何配置。</p>' +
            '</div>';
    }

    function heroBannerHtml() {
        if (!S.error) return '';
        return '<div class="card oc-card oc-error">' +
            '<div class="oc-error-title">与助手通信失败</div>' +
            '<div class="oc-p">' + esc(S.error) + '</div>' +
            '<button class="btn btn-ghost btn-sm" data-oc-action="refresh">重试</button>' +
            '</div>';
    }

    function statusCardHtml() {
        var s = S.status;
        var b = s.bridge || {};
        var entries = b.entries || [];
        var installed = b.installed;
        return '' +
            '<div class="card oc-card oc-status-card">' +
                '<div class="oc-card-head">' +
                    '<div class="oc-card-title">连接状态</div>' +
                    '<button class="btn btn-ghost btn-sm" data-oc-action="refresh"' + (S.busy || S.loading ? ' disabled' : '') + '>刷新</button>' +
                '</div>' +
                '<div class="oc-kv">' +
                    '<div class="oc-kv-row"><span class="oc-k">Home Assistant</span>' +
                        '<span class="oc-v">' + esc(s.ha_version || '未知') +
                        '<span class="oc-ok">✓ 满足 ≥ ' + esc(s.min_ha_version || '2026.10.0') + '</span></span></div>' +
                    '<div class="oc-kv-row"><span class="oc-k">OneConnect Bridge</span>' +
                        '<span class="oc-v">' + (installed
                            ? '已安装 <code>v' + esc(b.version || '?') + '</code>'
                            : '<span class="oc-warn-inline">未安装</span>') + '</span></div>' +
                    '<div class="oc-kv-row"><span class="oc-k">父网关</span>' +
                        '<span class="oc-v">' + (entries.length
                            ? entries.length + ' 个已配置（' + entries.filter(function (e) { return e.online; }).length + ' 个在线）'
                            : (installed ? '尚未添加' : '—')) + '</span></div>' +
                '</div>' +
                (s.ha_api_error ? '<div class="oc-warn">读取 HA Core 状态失败：' + esc(s.ha_api_error) + '</div>' : '') +
                (s.registry_error ? '<div class="oc-warn">读取实体注册表失败：' + esc(s.registry_error) + '</div>' : '') +
                (installed && b.update_available
                    ? '<div class="oc-warn"><b>内置 Bridge 快照与已安装副本不一致</b>（内置 v' + esc(b.vendor_version || '?') +
                        ' / 已安装 v' + esc(b.version || '?') + '；同版本号也可能有慧尖补丁差异）。' +
                        '旧代码不认识 2OY9 的 virtual 服务，会导致「映射已写入，但重载失败 mapping_reload_failed」。' +
                        '请先同步内置 Bridge 补丁，然后重启 Home Assistant。' +
                        '<div class="oc-btnrow"><button class="btn btn-primary btn-sm" data-oc-action="sync-bridge"' + (S.busy ? ' disabled' : '') +
                        '>同步内置 Bridge 补丁…</button></div></div>'
                    : '') +
                (S.restartNotice
                    ? '<div class="oc-warn"><b>等待重启 Home Assistant</b>：' + esc(S.restartNotice) +
                        '<div class="oc-btnrow"><button class="btn btn-ghost btn-sm" data-oc-action="clear-restart">我已重启 HA，清除提示</button></div></div>'
                    : '') +
            '</div>';
    }

    function installCardHtml() {
        var b = S.status.bridge || {};
        var vendor = !!b.vendor_available;
        var vendorVersion = b.vendor_version || '2026.11.27';
        return '' +
            '<div class="card oc-card">' +
                '<div class="oc-card-title">第一步 · 安装 OneConnect Bridge</div>' +
                '<p class="oc-p">没有检测到 <code>custom_components/oneconnect_bridge</code>。' +
                    'OneConnect Bridge 负责与华为智慧生活通信，必须安装后才能使用本页。</p>' +
                '<p class="oc-p">使用加载项内置的<b>慧尖适配版</b> OneConnect Bridge 快照（基于上游 Apache-2.0，<b>v' + esc(vendorVersion) + '</b>，' +
                    '含 2OY9 virtual/10档速度力度/电量等补丁）一键复制到 HA 配置目录。安装过程不会修改加载项自身的代码。</p>' +
                '<div class="oc-btnrow">' +
                    (vendor
                        ? '<button class="btn btn-primary btn-sm" data-oc-action="install"' + (S.busy ? ' disabled' : '') + '>从内置快照安装…</button>'
                        : '<span class="oc-warn-inline">本次镜像未内置 Bridge 快照，请用 HACS 安装。</span>') +
                    '<a class="btn btn-ghost btn-sm" href="https://github.com/duanyudan86/ha-oneconnect-bridge" target="_blank" rel="noopener noreferrer">查看 HACS 仓库</a>' +
                '</div>' +
                '<p class="oc-hint">安装后需要 <b>重启 Home Assistant</b>；重启后刷新本页，会出现「一键添加 OneConnect Bridge 集成」按钮（调用 HA 配置流程自动创建条目，无需自己到设置页搜索）。</p>' +
            '</div>';
    }

    function pairingStepsHtml(compact, existing) {
        var stepOne = existing
            ? '<li><b>父网关集成已添加</b>：无需再去 HA「设备与服务」重复添加；配对 PIN 会显示在本页。</li>'
            : '<li><b>在本页添加父网关</b>：点「一键添加 OneConnect Bridge 集成…」→ 选择与手机同一网段的 IPv4 网卡；无需去 HA 设置页搜索。</li>';
        var stepTwo = existing
            ? '<li><b>记下配对 PIN</b>：本页显示的 PIN 约 5 分钟有效；未显示时点「刷新配对 PIN」或「重新生成配对 PIN」。</li>'
            : '<li><b>记下配对 PIN</b>：添加完成后本页会自动显示 PIN（约 5 分钟有效），无需去 HA 通知中心查看。</li>';
        var steps = '' +
            '<ol class="oc-steps">' +
                stepOne +
                stepTwo +
                '<li><b>手机配对</b>：打开华为智慧生活 App → 添加设备/网关 → 选择发现到的网关，手动输入 PIN。</li>' +
                '<li><b>等它上线</b>：回到本页，「父网关」显示在线后，在下方勾选要接入的开窗器 → 生成映射并重载。</li>' +
            '</ol>';
        if (compact) return '<details class="oc-details"><summary>配对向导（首次使用）</summary>' + steps + '</details>';
        return steps;
    }

    function pairingCardHtml() {
        var b = S.status.bridge || {};
        var ready = b.config_flow_ready !== false;
        var notReady = !ready
            ? '<div class="oc-warn"><b>Home Assistant 还没有加载 OneConnect Bridge。</b> ' +
                esc(b.config_flow_error || '刚安装/同步 Bridge 后必须先完整重启 Home Assistant，再回来刷新本页。') +
                '<div class="oc-btnrow"><button class="btn btn-primary btn-sm" data-oc-action="refresh"' + (S.loading ? ' disabled' : '') + '>重启后我已刷新</button></div></div>'
            : '';
        return '' +
            '<div class="card oc-card">' +
                '<div class="oc-card-title">第一步 · 完成父网关配对</div>' +
                '<p class="oc-p">OneConnect Bridge 已安装' + (S.justInstalled || !ready ? '，但需要先<b>重启 Home Assistant</b> 让它加载' : '，但还没有父网关条目') +
                    '。' + (ready
                        ? '可点下方按钮由本页调用 HA 配置流程创建条目（自动选好局域网网卡），然后按配对向导用华为 App 完成配对。'
                        : '重启 Home Assistant 前，「一键添加集成」会返回 Invalid handler specified；请先完成重启并刷新本页。') + '</p>' +
                   notReady +
                   pairingStepsHtml(false) +
                   '<div class="oc-btnrow">' +
                       (ready ? '<button class="btn btn-primary btn-sm" data-oc-action="add-integration"' + ((S.busy || S.loading) ? ' disabled' : '') + '>一键添加 OneConnect Bridge 集成…</button>' : '') +
                       '<button class="btn btn-ghost btn-sm" data-oc-action="open-pairing">打开配对向导</button>' +
                    '<button class="btn btn-ghost btn-sm" data-oc-action="refresh"' + (S.loading ? ' disabled' : '') + '>我已配对，刷新</button>' +
                '</div>' +
            '</div>';
    }

    function gatewayCardHtml() {
        var entries = S.status.bridge.entries || [];
        var gateway = selectedGateway();
        if (!gateway) return '';
        var online = gateway.online === true;
        var onlineText = gateway.online === true ? '在线' : (gateway.online === false ? '离线' : '未知');
        var count = (gateway.ha_child_count != null ? gateway.ha_child_count : (gateway.children || []).length);
        var children = gateway.children || [];
        var chips = children.map(function (child) {
            var label = child.friendly_name || child.key;
            return '<span class="oc-chip' + (child.managed ? ' is-managed' : '') + '" title="' + esc(child.key) + '">' +
                esc(label) + ' <small>' + esc(child.product_id || '') + (child.stale ? ' · 映射过期' : '') + '</small>' +
                // 按 child_key 删除，不依赖当前实体是否仍可枚举：禁用/删除/
                // 改 entity_id 的孤儿映射也必须能从父网关卡清理。
                mappingDeleteButtonsHtml(
                    [{ key: child.key, entry_id: gateway.entry_id }], label
                ) +
                '</span>';
        }).join('');
        var staleChildren = children.filter(function (child) { return child && child.stale; });
        var staleChildWarning = staleChildren.length
            ? '<div class="oc-warn"><b>映射已过期：</b>' + staleChildren.map(function (child) {
                var pairs = staleMappingDetails([{
                    stale: true,
                    stale_bindings: child.stale_bindings || []
                }]);
                return esc(child.friendly_name || child.key) +
                    (pairs.length ? '（' + esc(pairs.join('；')) + '）' : '');
            }).join('、') +
                '。HA 里改过 entity_id，映射仍绑定旧实体，华为 App 里对应控制会失效；请删除旧映射后按当前实体重新保存。</div>'
            : '';
        var selector = '';
        if (entries.length > 1) {
            selector = '<label class="oc-select-row">父网关 <select class="oc-select" data-oc-change="gateway"' + (S.busy ? ' disabled' : '') + '>' +
                entries.map(function (entry) {
                    return '<option value="' + esc(entry.entry_id) + '"' + (entry.entry_id === gateway.entry_id ? ' selected' : '') + '>' +
                        esc(entry.serial || entry.title) + '（' + (entry.online ? '在线' : '离线') + '）</option>';
                }).join('') + '</select></label>';
        }
        return '' +
            '<div class="card oc-card">' +
                '<div class="oc-card-head">' +
                    '<div class="oc-card-title">父网关<span class="oc-tag">' + (children.length) + ' 个子设备</span></div>' +
                    '<div class="oc-btnrow">' +
                        '<button class="btn btn-ghost btn-sm" data-oc-action="reload"' + (S.busy || !gateway.reload_entity_id ? ' disabled' : '') + '>重载子设备配置</button>' +
                        '<button class="btn btn-ghost btn-sm" data-oc-action="edit-interface"' + (S.busy ? ' disabled' : '') + '>更改网卡…</button>' +
                        '<button class="btn btn-ghost btn-sm" data-oc-action="open-pairing">配对向导</button>' +
                    '</div>' +
                '</div>' +
                selector +
                '<div class="oc-gw">' +
                    '<div class="oc-gw-head">' +
                        '<span class="dot ' + (online ? 'dot-online' : 'dot-offline') + '"></span>' +
                        '<span class="oc-gw-sn">' + esc(gateway.serial || gateway.title) + '</span>' +
                        '<span class="oc-pill oc-pill-' + (online ? 'ok' : 'warn') + '">' + esc(onlineText) + '</span>' +
                        '<span class="oc-muted">子设备 ' + esc(count) + ' / 64</span>' +
                    '</div>' +
                    (gateway.pairing && gateway.pairing.pin
                        ? '<div class="oc-warn"><b>OneConnect 配对 PIN：</b><code class="oc-pairing-pin">' +
                            esc(gateway.pairing.pin) + '</code> <span class="oc-muted">' +
                            esc(gateway.pairing.expires_hint || '约 5 分钟') + '</span>' +
                            '<div class="oc-hint">在华为智慧生活 App → 添加设备/网关 → 选择发现到的网关 → 手动输入 PIN。本页已自动读取 HA 配对通知，无需去 HA 通知中心。</div></div>'
                        : '') +
                    ((!gateway.pairing || !gateway.pairing.pin) && S.status.pairing_error
                        ? '<div class="oc-warn">读取 HA 配对通知失败：' + esc(S.status.pairing_error) +
                            '。当前无法确认是否存在 PIN，请检查 HA WebSocket/通知读取后刷新，不要反复重新生成。</div>'
                        : '') +
                    (chips ? '<div class="oc-chips">' + chips + '</div>' : '<div class="oc-hint">还没有已注册的子设备。</div>') +
                    staleChildWarning +
                    retiredModelsWarningHtml(children) +
                    '<div class="oc-meta">映射文件：<code>' + esc(gateway.mapping_path) + '</code>' +
                        (gateway.interface_ip ? ' · 网卡 <code>' + esc(gateway.interface_ip) + '</code>' : '') + '</div>' +
                    (gateway.mapping_error ? '<div class="oc-warn">' + esc(gateway.mapping_error) + '</div>' : '') +
                    (!gateway.reload_entity_id ? '<div class="oc-hint">未找到重载按钮实体：父网关离线时无法重载，请稍后再试。</div>' : '') +
                '</div>' +
            '</div>';
    }

    function resultCardHtml() {
        var result = S.lastResult;
        if (!result) return '';
        var currentGateway = selectedGateway();
        if (result.entry_id && currentGateway && result.entry_id !== currentGateway.entry_id) return '';
        var ok = result.ok === true && !(result.reload && result.reload.warning);
        var isDelete = !!result.removed;
        var added = result.added || [];
        var notes = result.notifications || [];
        return '' +
            '<div class="card oc-card oc-result ' + (ok ? 'is-ok' : 'is-warn') + '">' +
                '<div class="oc-card-head">' +
                    '<div class="oc-card-title">' +
                        (isDelete
                            ? (ok ? '已删除华为映射' : '映射已删除，重载待确认')
                            : (ok ? '已接入华为智慧生活' : '映射已写入，注册待确认')) +
                    '</div>' +
                    '<button class="btn btn-ghost btn-sm" data-oc-action="dismiss-result" aria-label="关闭结果提示">×</button>' +
                '</div>' +
                (isDelete
                    ? '<div class="oc-meta">已删除映射：<code>' + esc(result.removed) + '</code></div>'
                    : '') +
                (added.length
                    ? '<ul class="oc-result-list">' + added.map(function (item) {
                        return '<li><b>' + esc(item.name) + '</b><span>' + esc(item.entity_id) +
                            (item.template ? ' · ' + esc(item.template) : '') + '</span></li>';
                    }).join('') + '</ul>'
                    : '') +
                '<div class="oc-meta">写入前已备份：<code>' + esc(result.backup || '') + '</code>' +
                    (result.comments_preserved === false ? '（原注释未能保留）' : '') + '</div>' +
                (!ok && result.error ? '<div class="oc-warn">' + esc(result.error) + '</div>' : '') +
                reloadWarningHtml(result) +
                (result.reload && result.reload.pending && result.reload.pending.length
                    ? '<div class="oc-meta">待云端确认的子设备键：<code>' + esc(result.reload.pending.join(', ')) + '</code></div>'
                    : '') +
                (notes.length
                    ? '<div class="oc-warn"><b>HA 通知：</b>' + notes.map(function (note) {
                        return '<div>' + esc(note.title) + '：' + esc(note.message) + '</div>';
                    }).join('') + '</div>'
                    : '') +
                (!ok ? '<div class="oc-btnrow"><button class="btn btn-ghost btn-sm" data-oc-action="reload"' + (S.busy ? ' disabled' : '') + '>再试一次重载</button></div>' : '') +
            '</div>';
    }

    function devicesCardHtml() {
        var s = S.status;
        var gateway = selectedGateway();
        var openers = S.openers;
        if (!openers) {
            return '' +
                '<div class="card oc-card">' +
                    '<div class="oc-card-title">选择要接入的开窗器</div>' +
                    (S.openersError
                        ? '<div class="oc-warn">读取开窗器失败：' + esc(S.openersError) + '</div>' +
                          '<button class="btn btn-ghost btn-sm" data-oc-action="refresh">重试</button>'
                        : '<div class="oc-loading"><span class="oc-spinner"></span>正在读取本机开窗器…</div>') +
                '</div>';
        }
        var items = openers.items || [];
        var mappedCount = items.filter(function (item) { return item.mapped && item.mapped.length; }).length;
        var mappedDisabled = gateway && gateway.mapping_error;
        var list = items.map(function (item) {
            var isMapped = !!(item.mapped && item.mapped.length);
            var stalePairs = staleMappingDetails(item.mapped);
            var isStale = isMapped && (item.mapping_stale === true || stalePairs.length > 0);
            var checked = S.selected.has(item.entity_id);
            var mappedInfo = isMapped ? item.mapped.map(function (m) {
                return m.serial.slice(-4) + '/' + m.key;
            }).join('、') : '';
            var position = (item.position === null || item.position === undefined)
                ? '—' : (item.position + '%');
            var stateText = item.state === 'open' ? '打开' : (item.state === 'closed' ? '关闭' : item.state);
            var rowTag = isMapped ? 'div' : 'label';
            var rowClose = isMapped ? '</div>' : '</label>';
            return '' +
                '<' + rowTag + ' class="oc-device' + (isMapped ? ' is-mapped' : '') + (checked ? ' is-selected' : '') + '">' +
                    '<input type="checkbox" class="oc-check" data-oc-change="select" data-entity-id="' + esc(item.entity_id) + '"' +
                        (checked ? ' checked' : '') + ((isMapped || S.busy) ? ' disabled' : '') + '>' +
                    '<span class="oc-device-body">' +
                        '<span class="oc-device-top">' +
                            '<span class="oc-device-name">' + esc(item.name) + '</span>' +
                            '<span class="oc-device-actions">' +
                                (isMapped
                                    ? '<span class="oc-badge is-mapped">' + (isStale ? '映射过期' : '已映射') + '</span>'
                                    : '<span class="oc-badge">可接入</span>') +
                                (isMapped ? mappingDeleteButtonsHtml(item.mapped, item.name) : '') +
                            '</span>' +
                        '</span>' +
                        '<span class="oc-device-meta"><code>' + esc(item.entity_id) + '</code></span>' +
                        '<span class="oc-device-meta">SN ' + esc(item.device_sn) + ' · ' + esc(stateText) +
                            ' · 位置 ' + esc(position) +
                            (item.can_position ? '' : ' · 不支持百分比') +
                            (item.tilt_capable ? ' · 支持内倒' : ' · 无内倒控制') + '</span>' +
                        (isMapped ? '<span class="oc-device-meta oc-mapped-to">已写入 ' + esc(mappedInfo) + '</span>' : '') +
                        (isStale
                            ? '<span class="oc-device-meta oc-warn-inline">映射已过期' +
                                (stalePairs.length ? '：' + esc(stalePairs.join('；')) : '') +
                                '。请删除旧映射后按当前实体重新保存。</span>'
                            : '') +
                    '</span>' +
                rowClose;
        }).join('');
        var footerNote = '';
        if (mappedDisabled) {
            footerNote = '<div class="oc-warn">' + esc(gateway.mapping_error) + '，修复前无法保存。' +
                (gateway.mapping_error.indexOf('enabled') >= 0
                    ? '请打开 <code>.storage/oneconnect_bridge/gateways/' + esc(gateway.serial) + '/mapping.yaml</code>，把 <code>enabled: true</code> 后重载。'
                    : '') + '</div>';
        } else if (!gateway) {
            footerNote = '<div class="oc-hint">请先完成父网关配对。</div>';
        } else {
            var chosenModel = currentModel();
            footerNote = '<div class="oc-hint">写入前会自动备份原 <code>mapping.yaml</code>，已有手工条目（包括其它示例设备）原样保留。' +
                '新增子设备使用 <b>' + esc(modelText(chosenModel)) + '</b>' +
                (chosenModel.verified ? '（HA 专属物模型，最稳）' : '（自定义物模型，需云端实际接受）') + '。</div>';
            var compatProblem = modelSelectionProblem();
            if (compatProblem) footerNote += '<div class="oc-warn">' + esc(compatProblem) + '</div>';
        }
        return '' +
            '<div class="card oc-card">' +
                '<div class="oc-card-head">' +
                    '<div class="oc-card-title">选择要接入的开窗器<span class="oc-tag">' + (items.length - mappedCount) + ' 台未映射</span></div>' +
                    '<span class="oc-muted">共 ' + items.length + ' 台 · 已映射 ' + mappedCount + ' 台</span>' +
                '</div>' +
                '<p class="oc-p">仅列出本机慧尖集成、<code>unique_id</code> 以 <code>_cover</code> 结尾的 cover 实体（不看实体名字，改名/换房间不受影响）。</p>' +
                modelOptionsHtml() +
                (openers.ha_api_ok === false ? '<div class="oc-warn">HA Core 状态读取失败，名称/位置可能不准确：' + esc(openers.ha_api_error || '') + '</div>' : '') +
                (items.length
                    ? '<div class="oc-device-list">' + list + '</div>'
                    : '<div class="oc-empty">没有发现慧尖开窗器。请确认慧尖集成已加载、至少有一台开窗器已接入本机 HA。</div>') +
                footerNote +
                '<div class="oc-actionbar">' +
                    '<div>已选 <b id="ocSelectedCount">' + S.selected.size + '</b> 台' +
                        '<span class="oc-muted"> · 使用 ' + esc(modelText(currentModel())) + ' 物模型</span></div>' +
                    '<button class="btn btn-primary btn-sm" id="ocSaveBtn" data-oc-action="save"' +
                        (canSaveNow() ? '' : ' disabled') + '>生成映射并重载…</button>' +
                '</div>' +
            '</div>';
    }

    function haDeviceById(entityId) {
        var items = (S.haDevices && S.haDevices.items) || [];
        for (var i = 0; i < items.length; i++) {
            if (items[i].entity_id === entityId) return items[i];
        }
        return null;
    }

    function canSaveHaNow() {
        if (S.busy || !S.status || !S.status.enabled || !S.status.ha_version_ok) return false;
        var gateway = selectedGateway();
        if (!gateway || !gateway.mapping_ready || gateway.mapping_error) return false;
        return S.haSelected.size > 0;
    }

    function haDevicesCardHtml() {
        var data = S.haDevices;
        if (!data) {
            return '' +
                '<div class="card oc-card">' +
                    '<div class="oc-card-title">其他 HA 设备<span class="oc-tag">实验</span></div>' +
                    (S.haError
                        ? '<div class="oc-warn">读取全屋目录失败：' + esc(S.haError) + '</div>'
                        : '<div class="oc-loading"><span class="oc-spinner"></span>正在读取其它 HA 设备…</div>') +
                '</div>';
        }
        var items = data.items || [];
        var unsupported = data.unsupported || [];
        var list = items.map(function (item) {
            var isMapped = !!(item.mapped && item.mapped.length);
            var stalePairs = staleMappingDetails(item.mapped);
            var isStale = isMapped && (item.mapping_stale === true || stalePairs.length > 0);
            var checked = S.haSelected.has(item.entity_id);
            var mappedInfo = isMapped ? item.mapped.map(function (m) { return m.key; }).join('、') : '';
            var badge = isMapped ? '<span class="oc-badge is-mapped">' + (isStale ? '映射过期' : '已映射') + '</span>'
                : '<span class="oc-badge">' + esc(item.template_label) + '</span>';
            var rowTag = isMapped ? 'div' : 'label';
            var rowClose = isMapped ? '</div>' : '</label>';
            return '' +
                '<' + rowTag + ' class="oc-device' + (isMapped ? ' is-mapped' : '') + (checked ? ' is-selected' : '') + '">' +
                    '<input type="checkbox" class="oc-check" data-oc-change="ha-select" data-ha-entity-id="' + esc(item.entity_id) + '"' +
                        (checked ? ' checked' : '') + ((isMapped || S.busy) ? ' disabled' : '') + '>' +
                    '<span class="oc-device-body">' +
                        '<span class="oc-device-top"><span class="oc-device-name">' + esc(item.name) + '</span>' +
                            '<span class="oc-device-actions">' + badge +
                                (isMapped ? mappingDeleteButtonsHtml(item.mapped, item.name) : '') +
                            '</span></span>' +
                        '<span class="oc-device-meta"><code>' + esc(item.entity_id) + '</code></span>' +
                        '<span class="oc-device-meta">' + esc(item.type_label || item.domain) + ' · ' +
                            (item.online ? '在线' : '离线') + ' · 模板 ' + esc(item.template + ' ' + item.template_label) + '</span>' +
                        (item.warning ? '<span class="oc-device-meta oc-warn-inline">' + esc(item.warning) + '</span>' : '') +
                        (isMapped ? '<span class="oc-device-meta oc-mapped-to">已写入 ' + esc(mappedInfo) + '</span>' : '') +
                        (isStale
                            ? '<span class="oc-device-meta oc-warn-inline">映射已过期' +
                                (stalePairs.length ? '：' + esc(stalePairs.join('；')) : '') +
                                '。请删除旧映射后按当前实体重新保存。</span>'
                            : '') +
                    '</span>' +
                rowClose;
        }).join('');
        var unsupportedHtml = '';
        if (unsupported.length) {
            unsupportedHtml = '<details class="oc-details"><summary>暂不支持 ' + unsupported.length + ' 台（不写入映射）</summary>' +
                '<ul class="oc-unsupported-list">' + unsupported.map(function (item) {
                    return '<li>' + esc(item.name) + ' <code>' + esc(item.entity_id) + '</code> <small>' +
                        esc(item.domain) + (item.reason ? ' · ' + esc(item.reason) : '') + '</small></li>';
                }).join('') + '</ul></details>';
        }
        return '' +
            '<div class="card oc-card">' +
                '<div class="oc-card-head">' +
                    '<div class="oc-card-title">其他 HA 设备<span class="oc-tag">实验</span></div>' +
                    '<span class="oc-muted">可接入 ' + items.length + ' 台 · 目录共 ' + (data.total || (items.length + unsupported.length)) + ' 台</span>' +
                '</div>' +
                '<p class="oc-p">复用慧尖 Web 的 HA 全屋目录，按设备类型自动匹配华为 HA 专属物模型：' +
                    '<b>灯 → 9MU7 智控灯泡</b>、<b>空调 → 9MXO 智控空调</b>、<b>开关 → 9MTX 智控断路器</b>。' +
                    '不支持的域不显示可选，也不会写入。</p>' +
                (items.length
                    ? '<div class="oc-device-list">' + list + '</div>'
                    : '<div class="oc-empty">全屋目录里暂时没有可接入的其它 HA 设备（灯 / 空调 / 开关）。</div>') +
                unsupportedHtml +
                '<div class="oc-actionbar">' +
                    '<div>已选 <b id="ocHaSelectedCount">' + S.haSelected.size + '</b> 台' +
                        '<span class="oc-muted"> · 按类型自动选模板</span></div>' +
                    '<button class="btn btn-primary btn-sm" id="ocHaSaveBtn" data-oc-action="save-ha"' +
                        (canSaveHaNow() ? '' : ' disabled') + '>生成映射并重载…</button>' +
                '</div>' +
            '</div>';
    }

    function render() {
        var root = document.getElementById('huaweiRoot');
        if (!root) return;
        var html = heroHtml();
        if (!S.status) {
            if (S.error) {
                html += heroBannerHtml();
            } else {
                html += '<div class="card oc-card"><div class="oc-loading"><span class="oc-spinner"></span>正在检测加载项助手与 HA 状态…</div></div>';
            }
            root.innerHTML = html;
            return;
        }
        var s = S.status;
        html += heroBannerHtml();
        if (!s.ha_version_ok) {
            html += gateHtml();
            root.innerHTML = html;
            return;
        }
        html += disclaimerHtml();
        if (!s.enabled) {
            root.innerHTML = html;
            return;
        }
        html += statusCardHtml();
        if (!s.bridge || !s.bridge.installed) {
            html += installCardHtml();
            root.innerHTML = html;
            return;
        }
        var entries = (s.bridge.entries) || [];
        if (!entries.length) {
            html += pairingCardHtml();
        } else {
            html += gatewayCardHtml();
            html += resultCardHtml();
            html += devicesCardHtml();
            html += haDevicesCardHtml();
            html += '<div class="oc-howto-link"><button class="btn btn-ghost btn-sm" data-oc-action="open-pairing">首次使用？打开配对向导</button></div>';
        }
        root.innerHTML = html;
    }

    function updateSelectionUi() {
        var root = document.getElementById('huaweiRoot');
        if (!root) return;
        var checks = root.querySelectorAll('[data-oc-change="select"]');
        Array.prototype.forEach.call(checks, function (box) {
            var on = S.selected.has(box.getAttribute('data-entity-id'));
            box.checked = on;
            var row = box.closest('.oc-device');
            if (row) row.classList.toggle('is-selected', on);
        });
        var count = document.getElementById('ocSelectedCount');
        if (count) count.textContent = String(S.selected.size);
        var button = document.getElementById('ocSaveBtn');
        if (button) button.disabled = !canSaveNow();
    }

    function updateHaSelectionUi() {
        var root = document.getElementById('huaweiRoot');
        if (!root) return;
        var checks = root.querySelectorAll('[data-oc-change="ha-select"]');
        Array.prototype.forEach.call(checks, function (box) {
            var on = S.haSelected.has(box.getAttribute('data-ha-entity-id'));
            box.checked = on;
            var row = box.closest('.oc-device');
            if (row) row.classList.toggle('is-selected', on);
        });
        var count = document.getElementById('ocHaSelectedCount');
        if (count) count.textContent = String(S.haSelected.size);
        var button = document.getElementById('ocHaSaveBtn');
        if (button) button.disabled = !canSaveHaNow();
    }

    // ------------------------------------------------------------------ 弹窗

    function modalResultBanner() {
        var result = S.modalResult;
        if (!result) return '';
        var ok = result.ok === true;
        return '' +
            '<div class="oc-modal-banner ' + (ok ? 'is-ok' : 'is-warn') + '">' +
                '<b>' + (ok ? '已接入 ' + (result.added || []).length + ' 台设备' : '映射已写入，但注册待确认') + '</b>' +
                (ok ? '<span>华为智慧生活里应该已经出现这些设备（可能需要下拉刷新）。</span>'
                    : '<span>' + esc(result.error || '') + '</span>') +
            '</div>';
    }

    function renderModal() {
        var host = document.getElementById('ocModalRoot');
        if (!host) return;
        if (!S.modal) {
            host.hidden = true;
            host.innerHTML = '';
            document.body.classList.remove('oc-modal-open');
            return;
        }
        host.hidden = false;
        document.body.classList.add('oc-modal-open');
        var title = '';
        var body = '';
        var footer = '';
        var busy = S.modalBusy;
        var errorHtml = S.modalError ? '<div class="oc-warn">' + esc(S.modalError) + '</div>' : '';

        if (S.modal === 'save') {
            var items = Array.from(S.selected).map(openerById).filter(Boolean);
            var gateway = selectedGateway();
            var saveModel = currentModel();
            title = '确认接入 ' + items.length + ' 台开窗器';
            body = '' +
                '<p class="oc-p">将向父网关 <code>' + esc(gateway ? gateway.serial : '') + '</code> 的 <code>mapping.yaml</code> 追加以下子设备：</p>' +
                '<ul class="oc-result-list">' + items.map(function (item) {
                    return '<li><b>' + esc(item.name) + '</b><span>' + esc(item.entity_id) + '</span></li>';
                }).join('') + '</ul>' +
                '<div class="oc-note">' +
                    '<div>· 物模型：<b>' + esc(modelText(saveModel)) + '</b>（' + esc(saveModel.note || '') + '）</div>' +
                    '<div>· 写入前自动备份原 mapping 文件；已有手工条目保留</div>' +
                    '<div>· 写入后自动触发 OneConnect Bridge 的「重载子设备配置」，并等待云端注册（最长约 25 秒）</div>' +
                '</div>' + errorHtml +
                (busy ? '<div class="oc-loading"><span class="oc-spinner"></span>正在写入映射并等待云端注册…请不要关闭此页面</div>' : '');
            footer = '' +
                '<button class="btn btn-ghost btn-sm" data-oc-action="close-modal"' + (busy ? ' disabled' : '') + '>取消</button>' +
                '<button class="btn btn-primary btn-sm" data-oc-action="confirm-save"' + (busy ? ' disabled' : '') + ' data-autofocus>' +
                    (busy ? '处理中…' : '确认写入并重载') + '</button>';
        } else if (S.modal === 'save-ha') {
            var haItems = Array.from(S.haSelected).map(haDeviceById).filter(Boolean);
            var haGateway = selectedGateway();
            title = '确认接入 ' + haItems.length + ' 台 HA 设备';
            body = '' +
                '<p class="oc-p">将向父网关 <code>' + esc(haGateway ? haGateway.serial : '') + '</code> 的 <code>mapping.yaml</code> 追加以下 HA 设备（自动按类型选模板）：</p>' +
                '<ul class="oc-result-list">' + haItems.map(function (item) {
                    return '<li><b>' + esc(item.name) + '</b><span>' + esc(item.entity_id) + ' → ' +
                        esc(item.template + ' ' + item.template_label) + '</span></li>';
                }).join('') + '</ul>' +
                '<div class="oc-note">' +
                    '<div>· 灯 → <b>9MU7 智控灯泡</b>；空调 → <b>9MXO 智控空调</b>；开关 → <b>9MTX 智控断路器</b></div>' +
                    '<div>· 写入前自动备份原 mapping 文件；已有手工条目保留</div>' +
                    '<div>· 写入后自动触发 OneConnect Bridge 的「重载子设备配置」，并等待云端注册（最长约 25 秒）</div>' +
                '</div>' + errorHtml +
                (busy ? '<div class="oc-loading"><span class="oc-spinner"></span>正在写入映射并等待云端注册…请不要关闭此页面</div>' : '');
            footer = '' +
                '<button class="btn btn-ghost btn-sm" data-oc-action="close-modal"' + (busy ? ' disabled' : '') + '>取消</button>' +
                '<button class="btn btn-primary btn-sm" data-oc-action="confirm-save-ha"' + (busy ? ' disabled' : '') + ' data-autofocus>' +
                    (busy ? '处理中…' : '确认写入并重载') + '</button>';
        } else if (S.modal === 'delete') {
            var deleteTarget = S.deleteTarget || {};
            title = '删除华为映射';
            body = '' +
                '<p class="oc-p">确认删除 <b>' + esc(deleteTarget.name || '') + '</b> 在华为侧的映射？</p>' +
                '<div class="oc-note">' +
                    '<div>· 子设备键：<code>' + esc(deleteTarget.key || '') + '</code></div>' +
                    '<div>· 只删除 <code>mapping.yaml</code> 中的这个子设备并重载 Bridge；HA 实体/设备不动</div>' +
                    '<div>· 写入前自动备份原 mapping；重载后 Bridge 会从华为云移除该子设备</div>' +
                '</div>' + errorHtml +
                (busy ? '<div class="oc-loading"><span class="oc-spinner"></span>正在删除映射并等待 Bridge 重载…请不要关闭此页面</div>' : '');
            footer = '' +
                '<button class="btn btn-ghost btn-sm" data-oc-action="close-modal"' + (busy ? ' disabled' : '') + '>取消</button>' +
                '<button class="btn btn-primary btn-sm" data-oc-action="confirm-delete"' + (busy ? ' disabled' : '') + ' data-autofocus>' +
                    (busy ? '处理中…' : '确认删除') + '</button>';
        } else if (S.modal === 'add-integration') {
            title = '一键添加 OneConnect Bridge 集成';
            var ifaceOptions = (S.integrationOptions || []).map(function (item) {
                return '<option value="' + esc(item.value) + '"' + (item.value === S.integrationIface ? ' selected' : '') + '>' +
                    esc(item.label) + '</option>';
            }).join('');
            if (S.modalBusy) {
                body = '<p class="oc-p">正在向 Home Assistant 申请 OneConnect Bridge 配置流程并读取可用网卡…</p>' +
                    '<div class="oc-loading"><span class="oc-spinner"></span>正在读取 HA 网卡列表…</div>';
                footer = '<button class="btn btn-ghost btn-sm" data-oc-action="close-modal" disabled>取消</button>';
            } else if (!S.integrationFlow) {
                body = errorHtml + '<p class="oc-p">未能取得 OneConnect Bridge 配置表单。请确认 OneConnect Bridge 已安装且已重启 HA 加载，然后重试。</p>';
                footer = '<button class="btn btn-ghost btn-sm" data-oc-action="close-modal">取消</button>' +
                    '<button class="btn btn-primary btn-sm" data-oc-action="add-integration">重试</button>';
            } else {
                body = '' +
                    '<p class="oc-p">将调用 HA 的 OneConnect Bridge 配置流程，创建一条父网关集成条目，并使用下面选择的局域网网卡与华为智慧生活配对。</p>' +
                    '<label class="oc-select-row">局域网 IPv4 网卡 <select class="oc-select" data-oc-change="integration-iface"' + (busy ? ' disabled' : '') + '>' + ifaceOptions + '</select></label>' +
                    '<div class="oc-note">' +
                        '<div>· 请选择与手机同一局域网的 <code>192.168.x.x</code> 网卡，不要选 docker0 / hassio / tailscale。</div>' +
                        '<div>· 创建后 HA 会立即启动 OneConnect Bridge，并在持久通知里给出配对 <b>PIN</b>（约 5 分钟有效）。</div>' +
                        '<div>· 下一步：用华为智慧生活 App 按配对向导输入 PIN；本页不会持有华为账号或密码。</div>' +
                    '</div>' + errorHtml +
                    (busy ? '<div class="oc-loading"><span class="oc-spinner"></span>正在添加 OneConnect Bridge 集成…</div>' : '');
                footer = '' +
                    '<button class="btn btn-ghost btn-sm" data-oc-action="close-modal"' + (busy ? ' disabled' : '') + '>取消</button>' +
                    '<button class="btn btn-primary btn-sm" data-oc-action="confirm-add-integration"' + (busy ? ' disabled' : '') + '>确认添加并继续配对</button>';
            }
        } else if (S.modal === 'sync-bridge') {
            title = '同步内置 Bridge 补丁';
            var bridge = S.status.bridge || {};
            body = '' +
                '<p class="oc-p">将把加载项内置的 OneConnect Bridge 快照（<b>v' + esc(bridge.vendor_version || '?') + '</b>）' +
                    '同步到已安装副本（<code>/config/custom_components/oneconnect_bridge/</code>，当前 v' + esc(bridge.version || '?') + '）。</p>' +
                '<ul class="oc-bullets">' +
                    '<li>会先用加载项内置快照替换 <b>custom_components/oneconnect_bridge</b> 的代码（含 virtual 适配器）。</li>' +
                    '<li><b>不会动</b> <code>/config/.storage/oneconnect_bridge</code> 的父网关配对、子设备与 mapping，配对不会丢。</li>' +
                    '<li>覆盖前会备份已安装代码到加载项数据目录；旧代码仍在内存中，<b>完成后必须重启 Home Assistant</b>。</li>' +
                '</ul>' +
                '<label class="oc-check-row"><input type="checkbox" data-oc-change="sync-confirm"' + (S.syncConfirm ? ' checked' : '') + '>' +
                    '<span>我已确认要把内置 Bridge 快照同步到 HA 配置目录，并会重启 Home Assistant</span></label>' +
                errorHtml +
                (busy ? '<div class="oc-loading"><span class="oc-spinner"></span>正在备份并同步 OneConnect Bridge…</div>' : '');
            footer = '' +
                '<button class="btn btn-ghost btn-sm" data-oc-action="close-modal"' + (busy ? ' disabled' : '') + '>取消</button>' +
                '<button class="btn btn-primary btn-sm" data-oc-action="confirm-sync"' + ((busy || !S.syncConfirm) ? ' disabled' : '') + '>' +
                    (busy ? '同步中…' : '确认同步') + '</button>';
        } else if (S.modal === 'install') {
            title = '安装 OneConnect Bridge（内置快照）';
            body = '' +
                '<p class="oc-p">将从加载项内置的源码快照（Apache-2.0，<b>v' + esc((S.status.bridge || {}).vendor_version || '') + '</b>）' +
                    '复制到 <code>/config/custom_components/oneconnect_bridge/</code>。</p>' +
                '<ul class="oc-bullets">' +
                    '<li>这是第三方非官方集成，使用华为私有协议，风险自担。</li>' +
                    '<li>若目标目录已是完整安装，<b>不会覆盖</b>（请用同步或 HACS 管理版本）；若目录损坏（manifest 缺失/无效），会先备份再重装修复。</li>' +
                    '<li>复制完成后必须<b>重启 Home Assistant</b> 才会加载。</li>' +
                '</ul>' +
                '<label class="oc-check-row"><input type="checkbox" data-oc-change="install-confirm"' + (S.installConfirm ? ' checked' : '') + '>' +
                    '<span>我已确认要安装到 HA 配置目录，并知道需要重启 Home Assistant</span></label>' +
                errorHtml +
                (busy ? '<div class="oc-loading"><span class="oc-spinner"></span>正在复制 OneConnect Bridge…</div>' : '');
            footer = '' +
                '<button class="btn btn-ghost btn-sm" data-oc-action="close-modal"' + (busy ? ' disabled' : '') + '>取消</button>' +
                '<button class="btn btn-primary btn-sm" data-oc-action="confirm-install"' + ((busy || !S.installConfirm) ? ' disabled' : '') + '>' +
                    (busy ? '安装中…' : '确认安装') + '</button>';
        } else if (S.modal === 'pairing') {
            title = '配对向导';
            var pairingEntries = (S.status.bridge && S.status.bridge.entries) || [];
            var pairingGateway = selectedGateway();
            if (busy) {
                body = '<div class="oc-loading"><span class="oc-spinner"></span>正在读取 OneConnect 配对状态…</div>';
                footer = '<button class="btn btn-ghost btn-sm" data-oc-action="close-modal" disabled>取消</button>';
            } else if (!pairingEntries.length) {
                body = modalResultBanner() + errorHtml +
                    '<p class="oc-p">还没有添加 OneConnect Bridge 父网关。关闭本弹窗后，在主页点「一键添加 OneConnect Bridge 集成…」' +
                        '即可在本页完成创建和网卡选择，无需去 HA 设置页搜索集成。</p>';
                footer = '<button class="btn btn-ghost btn-sm" data-oc-action="close-modal">完成</button>';
            } else if (!pairingGateway) {
                body = modalResultBanner() + errorHtml + '<p class="oc-p">请先在主页选中一个父网关。</p>';
                footer = '<button class="btn btn-ghost btn-sm" data-oc-action="close-modal">完成</button>';
            } else if (pairingGateway.pairing && pairingGateway.pairing.pin) {
                body = modalResultBanner() + errorHtml +
                    '<p class="oc-p">检测到已添加父网关 <b>' + esc(pairingGateway.serial || pairingGateway.title) + '</b>，' +
                        '无需再添加集成。配对 PIN 已从 HA 通知读取：</p>' +
                    '<div class="oc-warn"><b>配对 PIN：</b><code class="oc-pairing-pin">' +
                        esc(pairingGateway.pairing.pin) + '</code> <span class="oc-muted">' +
                        esc(pairingGateway.pairing.expires_hint || '约 5 分钟') + '</span></div>' +
                    pairingStepsHtml(false, true) +
                    '<p class="oc-hint">配对需要手机与 HA 主机在同一 IPv4 局域网，且 HA 主机 UDP 5683 空闲、允许组播。</p>';
                footer = '' +
                    '<button class="btn btn-ghost btn-sm" data-oc-action="close-modal">完成</button>' +
                    '<button class="btn btn-ghost btn-sm" data-oc-action="refresh-pairing">刷新配对 PIN</button>' +
                    (pairingGateway.online !== true
                        ? '<button class="btn btn-primary btn-sm" data-oc-action="regen-pairing">重新生成配对 PIN…</button>'
                        : '');
            } else if (pairingGateway.online === true) {
                body = modalResultBanner() + errorHtml +
                    '<p class="oc-p">检测到父网关 <b>' + esc(pairingGateway.serial || pairingGateway.title) + '</b> 已在线，集成已添加，无需再次添加或重新配对。</p>' +
                    '<p class="oc-hint">直接到华为智慧生活 App 查看网关/设备，或回到本页刷新子设备并继续映射开窗器。</p>';
                footer = '<button class="btn btn-ghost btn-sm" data-oc-action="close-modal">完成</button>';
            } else {
                var pairingReadError = S.status && S.status.pairing_error;
                body = modalResultBanner() + errorHtml +
                    (pairingReadError
                        ? '<div class="oc-warn">读取 HA 配对通知失败：' + esc(pairingReadError) +
                            '。当前无法确认是否存在 PIN；请先检查 HA WebSocket/通知读取后刷新，不要反复重生成。</div>'
                        : '') +
                    '<p class="oc-p">已检测到父网关 <b>' + esc(pairingGateway.serial || pairingGateway.title) + '</b>' +
                        (pairingReadError
                            ? '。配对通知读取失败，不能据此判断是否已配对或 PIN 过期。</p>'
                            : '，但当前没有读到配对 PIN 通知（可能已配对、通知已过期，或 HA 尚未生成新 PIN）。</p>') +
                    pairingStepsHtml(false, true) +
                    '<p class="oc-hint">配对需要手机与 HA 主机在同一 IPv4 局域网，且 HA 主机 UDP 5683 空闲、允许组播。' +
                        '如尚未配对，点「重新生成配对 PIN…」会重载该父网关并发起新的配对。</p>';
                footer = '' +
                    '<button class="btn btn-ghost btn-sm" data-oc-action="close-modal">完成</button>' +
                    '<button class="btn btn-ghost btn-sm" data-oc-action="refresh-pairing">刷新配对 PIN</button>' +
                    '<button class="btn btn-primary btn-sm" data-oc-action="regen-pairing">重新生成配对 PIN…</button>';
            }
        } else if (S.modal === 'pairing-resend') {
            title = '重新生成 OneConnect 配对 PIN';
            var resendGateway = selectedGateway();
            body = '' +
                '<p class="oc-p">将重载父网关 <b>' + esc((resendGateway && (resendGateway.serial || resendGateway.title)) || '') +
                    '</b> 以重新发起配对并生成新的 PIN。</p>' +
                '<ul class="oc-bullets">' +
                    '<li>仅适用于尚未与华为智慧生活配对的父网关；已配对网关重载后不会生成新 PIN。</li>' +
                    '<li>重载会短暂断开该父网关，已有子设备映射不会丢失。</li>' +
                '</ul>' + errorHtml +
                (busy ? '<div class="oc-loading"><span class="oc-spinner"></span>正在重载父网关并读取新的配对 PIN…</div>' : '');
            footer = '' +
                '<button class="btn btn-ghost btn-sm" data-oc-action="close-modal"' + (busy ? ' disabled' : '') + '>取消</button>' +
                '<button class="btn btn-primary btn-sm" data-oc-action="confirm-regen-pairing"' + (busy ? ' disabled' : '') + '>' +
                    (busy ? '生成中…' : '确认重新生成') + '</button>';
        } else if (S.modal === 'interface') {
            title = '更改 OneConnect 父网关网卡';
            var ifaceOptions2 = (S.interfaceOptions || []).map(function (item) {
                return '<option value="' + esc(item.value) + '"' +
                    (item.value === S.interfaceValue ? ' selected' : '') + '>' + esc(item.label) + '</option>';
            }).join('');
            if (busy) {
                body = '<div class="oc-loading"><span class="oc-spinner"></span>正在读取父网关的网卡选项…</div>';
                footer = '<button class="btn btn-ghost btn-sm" data-oc-action="close-modal" disabled>取消</button>';
            } else if (!S.interfaceFlowId) {
                body = errorHtml + '<p class="oc-p">未能读取 OneConnect Bridge 的网卡选项，请关闭后重试。</p>';
                footer = '<button class="btn btn-ghost btn-sm" data-oc-action="close-modal">取消</button>' +
                    '<button class="btn btn-primary btn-sm" data-oc-action="edit-interface">重试</button>';
            } else {
                body = '' +
                    '<p class="oc-p">选择与华为智慧生活 App 手机同一局域网的 IPv4 网卡。保存后 HA 会自动重载该父网关。</p>' +
                    '<label class="oc-select-row">局域网 IPv4 网卡 <select class="oc-select" data-oc-change="interface"' +
                        (busy ? ' disabled' : '') + '>' + ifaceOptions2 + '</select></label>' +
                    '<p class="oc-hint">当前网卡：<code>' + esc((selectedGateway() && selectedGateway().interface_ip) || '未知') + '</code>。' +
                        '不要选 docker0 / hassio / tailscale；更改网卡后可能需要重新配对。</p>' + errorHtml;
                footer = '' +
                    '<button class="btn btn-ghost btn-sm" data-oc-action="close-modal"' + (busy ? ' disabled' : '') + '>取消</button>' +
                    '<button class="btn btn-primary btn-sm" data-oc-action="save-interface"' + (busy ? ' disabled' : '') + '>保存并重载</button>';
            }
        }

        host.innerHTML = '' +
            '<div class="oc-modal-mask" data-oc-action="close-modal"></div>' +
            '<div class="oc-modal-panel" role="dialog" aria-modal="true" aria-labelledby="ocModalTitle">' +
                '<div class="oc-modal-head">' +
                    '<div class="oc-modal-title" id="ocModalTitle">' + esc(title) + '</div>' +
                    '<button class="oc-modal-x" data-oc-action="close-modal" aria-label="关闭"' + (busy ? ' disabled' : '') + '>×</button>' +
                '</div>' +
                '<div class="oc-modal-body">' + body + '</div>' +
                '<div class="oc-modal-foot">' + footer + '</div>' +
            '</div>';
        var focusTarget = host.querySelector('[data-autofocus]');
        if (focusTarget && !busy) {
            try { focusTarget.focus(); } catch (e) { /* ignore */ }
        }
    }

    async function openInterfaceOptions() {
        if (S.busy) return;
        var gateway = selectedGateway();
        if (!gateway) return;
        S.lastFocus = document.activeElement;
        S.busy = true;
        S.modal = 'interface';
        S.modalBusy = true;
        S.modalError = null;
        S.interfaceFlowId = null;
        S.interfaceEntryId = gateway.entry_id;
        S.interfaceOptions = [];
        S.interfaceValue = '';
        render();
        renderModal();
        try {
            var result = await request('options/start', {
                method: 'POST',
                body: { entry_id: gateway.entry_id },
                timeout: TIMEOUTS.optionsStart,
            });
            S.interfaceFlowId = result.flow_id || '';
            S.interfaceEntryId = result.entry_id || gateway.entry_id;
            S.interfaceOptions = result.options || [];
            S.interfaceValue = result.current ||
                ((S.interfaceOptions[0] && S.interfaceOptions[0].value) || '');
        } catch (e) {
            S.modalError = e.message || String(e);
        } finally {
            S.busy = false;
            S.modalBusy = false;
            render();
            renderModal();
        }
    }

    async function saveInterfaceOptions() {
        if (S.modalBusy || !S.interfaceFlowId || !S.interfaceValue) return;
        S.modalBusy = true;
        S.modalError = null;
        renderModal();
        try {
            await request('options/save', {
                method: 'POST',
                body: { flow_id: S.interfaceFlowId, interface_ip: S.interfaceValue },
                timeout: TIMEOUTS.optionsSave,
            });
            S.interfaceFlowId = null;
            S.modal = null;
            S.modalBusy = false;
            toast('父网关网卡已保存；HA 会自动重载该父网关', 'ok');
            renderModal();
            await refreshAfterWrite();
        } catch (e) {
            S.modalBusy = false;
            S.modalError = e.message || String(e);
        } finally {
            S.modalBusy = false;
            render();
            renderModal();
        }
    }

    async function refreshPairingModal(reload) {
        if (S.busy) return;
        var gateway = selectedGateway();
        if (!gateway) return;
        S.busy = true;
        S.modal = 'pairing';
        S.modalBusy = true;
        S.modalError = null;
        render();
        renderModal();
        try {
            var result = await request('pairing/refresh', {
                method: 'POST',
                body: { entry_id: gateway.entry_id, reload: !!reload },
                timeout: TIMEOUTS.pairing,
            });
            gateway.pairing = result.pairing || null;
            if (result.pairing) {
                toast('已刷新 OneConnect 配对 PIN', 'ok');
            } else if (reload) {
                toast('已重载父网关，但暂未读到新的配对 PIN（可能已经配对）', 'warn');
            } else {
                toast('没有读到配对 PIN（可能已配对或通知已过期）', 'warn');
            }
        } catch (e) {
            S.modalError = e.message || String(e);
        } finally {
            S.busy = false;
            S.modalBusy = false;
            render();
            renderModal();
        }
    }

    function openModal(type) {
        if (S.busy) return;
        if (type === 'save' && !canSaveNow()) {
            if (!S.selected.size) toast('请先勾选至少一台开窗器', 'warn');
            return;
        }
        if (type === 'save-ha' && !canSaveHaNow()) {
            if (!S.haSelected.size) toast('请先勾选至少一台 HA 设备', 'warn');
            return;
        }
        S.lastFocus = document.activeElement;
        S.modal = type;
        S.modalBusy = false;
        S.modalError = null;
        S.modalResult = null;
        S.installConfirm = false;
        S.syncConfirm = false;
        renderModal();
    }

    function openDeleteModal(button) {
        if (S.busy) return;
        var key = button.getAttribute('data-child-key') || '';
        if (!key) return;
        S.lastFocus = document.activeElement;
        S.deleteTarget = {
            entry_id: button.getAttribute('data-entry-id') || '',
            key: key,
            name: button.getAttribute('data-device-name') || key,
        };
        S.modal = 'delete';
        S.modalBusy = false;
        S.modalError = null;
        S.modalResult = null;
        renderModal();
    }

    function closeModal() {
        if (S.modalBusy) return;
        if (S.modal === 'add-integration' && S.integrationFlow) {
            var flowId = S.integrationFlow;
            S.integrationFlow = null;
            request('integration/flow/cancel', { method: 'POST', body: { flow_id: flowId }, timeout: TIMEOUTS.cancel }).catch(function () {});
        }
        if (S.modal === 'interface' && S.interfaceFlowId) {
            var interfaceFlowId = S.interfaceFlowId;
            S.interfaceFlowId = null;
            request('options/cancel', { method: 'POST', body: { flow_id: interfaceFlowId }, timeout: TIMEOUTS.cancel }).catch(function () {});
        }
        S.integrationOptions = [];
        S.integrationIface = '';
        S.interfaceOptions = [];
        S.interfaceValue = '';
        S.interfaceEntryId = null;
        S.modal = null;
        S.modalError = null;
        S.modalResult = null;
        S.deleteTarget = null;
        S.installConfirm = false;
        renderModal();
        if (S.lastFocus && typeof S.lastFocus.focus === 'function') {
            try { S.lastFocus.focus(); } catch (e) { /* ignore */ }
        }
    }

    // ------------------------------------------------------------------ 交互

    function onRootClick(event) {
        var target = event.target.closest ? event.target.closest('[data-oc-action]') : null;
        if (!target) return;
        var action = target.getAttribute('data-oc-action');
        if (action === 'refresh') refresh();
        else if (action === 'clear-restart') {
            ackRestartNotice();
        }
        else if (action === 'install') openModal('install');
        else if (action === 'sync-bridge') openModal('sync-bridge');
        else if (action === 'add-integration') openAddIntegration();
        else if (action === 'save') openModal('save');
        else if (action === 'save-ha') openModal('save-ha');
        else if (action === 'remove-mapping') openDeleteModal(target);
        else if (action === 'reload') reloadSelected();
        else if (action === 'open-pairing') openModal('pairing');
        else if (action === 'edit-interface') openInterfaceOptions();
        else if (action === 'open-integrations') {
            window.open(window.location.origin + '/config/integrations/dashboard', '_blank', 'noopener');
        } else if (action === 'dismiss-result') {
            S.lastResult = null;
            render();
        }
    }

    function onRootChange(event) {
        var target = event.target;
        if (!target || !target.getAttribute) return;
        var kind = target.getAttribute('data-oc-change');
        if (kind === 'enabled') {
            setEnabled(target.checked);
        } else if (kind === 'gateway') {
            S.selectedEntryId = target.value;
            S.selected.clear();
            S.haSelected.clear();
            S.lastResult = null;
            render();
        } else if (kind === 'select') {
            var entityId = target.getAttribute('data-entity-id');
            if (!entityId) return;
            var selectedOpener = openerById(entityId);
            if (target.checked) S.selected.add(entityId); else S.selected.delete(entityId);
            updateSelectionUi();
        } else if (kind === 'ha-select') {
            var haEntityId = target.getAttribute('data-ha-entity-id');
            if (!haEntityId) return;
            if (target.checked) S.haSelected.add(haEntityId); else S.haSelected.delete(haEntityId);
            updateHaSelectionUi();
        } else if (kind === 'model') {
            S.model = target.value || '9MY5';
            render();
        } else if (kind === 'travel-length') {
            S.travelLength = target.value || '';
        }
    }

    function onModalClick(event) {
        var target = event.target.closest ? event.target.closest('[data-oc-action]') : null;
        if (!target) return;
        var action = target.getAttribute('data-oc-action');
        if (action === 'close-modal') closeModal();
        else if (action === 'confirm-save') confirmSave();
        else if (action === 'confirm-save-ha') confirmSaveHa();
        else if (action === 'confirm-delete') confirmDelete();
        else if (action === 'confirm-install') confirmInstall();
        else if (action === 'confirm-sync') confirmSyncBridge();
        else if (action === 'confirm-add-integration') confirmAddIntegration();
        else if (action === 'add-integration') openAddIntegration();
        else if (action === 'refresh-pairing') refreshPairingModal(false);
        else if (action === 'regen-pairing') {
            S.modal = 'pairing-resend';
            renderModal();
        } else if (action === 'confirm-regen-pairing') {
            refreshPairingModal(true);
        } else if (action === 'save-interface') {
            saveInterfaceOptions();
        } else if (action === 'edit-interface') {
            openInterfaceOptions();
        } else if (action === 'back-to-pairing') {
            S.modal = 'pairing';
            renderModal();
        }
        else if (action === 'open-integrations') {
            window.open(window.location.origin + '/config/integrations/dashboard', '_blank', 'noopener');
        }
    }

    function onModalChange(event) {
        var target = event.target;
        if (!target || !target.getAttribute) return;
        if (target.getAttribute('data-oc-change') === 'install-confirm') {
            S.installConfirm = !!target.checked;
            var button = document.querySelector('#ocModalRoot [data-oc-action="confirm-install"]');
            if (button) button.disabled = S.modalBusy || !S.installConfirm;
        } else if (target.getAttribute('data-oc-change') === 'sync-confirm') {
            S.syncConfirm = !!target.checked;
            var syncButton = document.querySelector('#ocModalRoot [data-oc-action="confirm-sync"]');
            if (syncButton) syncButton.disabled = S.modalBusy || !S.syncConfirm;
        } else if (target.getAttribute('data-oc-change') === 'integration-iface') {
            S.integrationIface = target.value || '';
        } else if (target.getAttribute('data-oc-change') === 'interface') {
            S.interfaceValue = target.value || '';
        }
    }

    // ------------------------------------------------------------------ 页签

    function switchTab(tab) {
        var isHuawei = tab === 'huawei';
        var isWeapp = tab === 'weapp';
        var isTuya = tab === 'tuya';
        var isApple = tab === 'apple';
        var isVivo = tab === 'vivo';
        document.body.classList.toggle('tab-huawei', isHuawei);
        document.body.classList.toggle('tab-weapp', isWeapp);
        document.body.classList.toggle('tab-tuya', isTuya);
        document.body.classList.toggle('tab-apple', isApple);
        document.body.classList.toggle('tab-vivo', isVivo);
        var panel = document.getElementById('huaweiPanel');
        if (panel) panel.hidden = !isHuawei;
        var weappPanel = document.getElementById('weappPanel');
        if (weappPanel) weappPanel.hidden = !isWeapp;
        var tuyaPanel = document.getElementById('tuyaPanel');
        if (tuyaPanel) tuyaPanel.hidden = !isTuya;
        var applePanel = document.getElementById('applePanel');
        if (applePanel) applePanel.hidden = !isApple;
        var vivoPanel = document.getElementById('vivoPanel');
        if (vivoPanel) vivoPanel.hidden = !isVivo;
        [
            ['tabHome', 'home'],
            ['tabHuawei', 'huawei'],
            ['tabTuya', 'tuya'],
            ['tabApple', 'apple'],
            ['tabVivo', 'vivo'],
            ['tabWeapp', 'weapp'],
        ].forEach(function (pair) {
            var el = document.getElementById(pair[0]);
            if (!el) return;
            var active = pair[1] === tab;
            el.classList.toggle('active', active);
            el.setAttribute('aria-selected', active ? 'true' : 'false');
        });
        // 窄屏顶栏变成单行横向滚动后，把刚选中的页签滚到可见区域；
        // 宽屏不溢出时不调用，避免无谓的整页滚动。
        var tabsBar = document.getElementById('topTabs');
        var activeTab = tabsBar ? tabsBar.querySelector('.top-tab.active') : null;
        if (tabsBar && activeTab && tabsBar.scrollWidth > tabsBar.clientWidth + 1
                && typeof activeTab.scrollIntoView === 'function') {
            try {
                activeTab.scrollIntoView({block: 'nearest', inline: 'center', behavior: 'smooth'});
            } catch (e) {
                try { activeTab.scrollIntoView(); } catch (e2) { /* 老浏览器忽略 */ }
            }
        }
        if (isHuawei && !S.loading) refresh();
        if (isTuya && window.TuyaLife && typeof window.TuyaLife.refresh === 'function') {
            try { window.TuyaLife.refresh(); } catch (e) { /* 涂鸦助手不可用时保留页内错误提示 */ }
        }
        if (isApple && window.AppleHome && typeof window.AppleHome.refresh === 'function') {
            try { window.AppleHome.refresh(); } catch (e) { /* Apple Home 助手不可用时保留页内错误提示 */ }
        }
        if (isVivo && window.VivoLife && typeof window.VivoLife.refresh === 'function') {
            try { window.VivoLife.refresh(); } catch (e) { /* vivo 助手不可用时保留页内错误提示 */ }
        }
        if (isWeapp && typeof window.loadRemoteControl === 'function') {
            try {
                var pending = window.loadRemoteControl();
                if (pending && pending.catch) pending.catch(function () {});
            } catch (e) { /* hub 暂不可用时保留卡片自己的错误提示 */ }
        }
    }

    function init() {
        if (S.initialized) return;
        S.initialized = true;
        var host = document.createElement('div');
        host.id = 'ocModalRoot';
        host.className = 'oc-modal-root';
        host.hidden = true;
        document.body.appendChild(host);
        var root = document.getElementById('huaweiRoot');
        if (root) {
            root.addEventListener('click', onRootClick);
            root.addEventListener('change', onRootChange);
        }
        host.addEventListener('click', onModalClick);
        host.addEventListener('change', onModalChange);
        var homeTab = document.getElementById('tabHome');
        var huaweiTab = document.getElementById('tabHuawei');
        var tuyaTab = document.getElementById('tabTuya');
        var appleTab = document.getElementById('tabApple');
        var vivoTab = document.getElementById('tabVivo');
        var weappTab = document.getElementById('tabWeapp');
        if (homeTab) homeTab.addEventListener('click', function () { switchTab('home'); });
        if (huaweiTab) huaweiTab.addEventListener('click', function () { switchTab('huawei'); });
        if (tuyaTab) tuyaTab.addEventListener('click', function () { switchTab('tuya'); });
        if (appleTab) appleTab.addEventListener('click', function () { switchTab('apple'); });
        if (vivoTab) vivoTab.addEventListener('click', function () { switchTab('vivo'); });
        if (weappTab) weappTab.addEventListener('click', function () { switchTab('weapp'); });
        document.addEventListener('keydown', function (event) {
            if (event.key === 'Escape' && S.modal && !S.modalBusy) closeModal();
        });
    }

    window.HuaweiLife = { init: init, refresh: refresh, switchTab: switchTab };

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', init);
    } else {
        init();
    }
})();
