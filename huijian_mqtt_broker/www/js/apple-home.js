/*
 * Apple Home 页签 —— 慧尖开窗器 × Home Assistant 内置 HomeKit Bridge
 *
 * 只调用加载项自己的 /api/apple-home/ 助手（nginx 反代到容器 127.0.0.1:11001），
 * 不直接碰 HA Core，也不在浏览器保存 HomeKit secret/二维码。
 * 创建桥走 HA config_flow；配对通知与二维码由助手经 HA WebSocket 读取后回传，
 * 二维码 SVG 以 data URL 在页内显示，不连外部 QR 服务。
 */
(function () {
    'use strict';

    var S = {
        status: null,
        openers: null,
        openersError: null,
        loading: false,
        error: null,
        busy: false,
        modal: null,          // null | 'add-bridge' | 'pairing' | 'options' | 'rename' | 'danger'
        modalBusy: false,
        modalError: null,
        flowId: null,
        domainOptions: [],
        selectedDomains: new Set(),
        pairing: null,
        pairingEntry: null,
        pairingError: null,
        optionEntryId: null,
        optionFlowId: null,
        optionStepId: '',
        optionFields: [],
        optionValues: {},
        optionRemovedTriggers: [],
        optionRemovedAggregates: [],
        renameEntryId: null,
        renameValue: '',
        dangerAction: null,
        dangerEntry: null,
        lastFocus: null,
        initialized: false,
    };
    var _refreshPromise = null;
    // 配对弹窗状态代际：写操作（创建/刷新/解除配对/关闭）每改一次 pairing
    // 弹窗就 +1；写之前启动的 /status 响应不得反向覆盖/关闭新弹窗。
    var _pairingRevision = 0;

    function esc(value) {
        return String(value == null ? '' : value).replace(/[&<>"']/g, function (ch) {
            return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch];
        });
    }

    function toast(message, type) {
        if (typeof showToast === 'function') {
            showToast(message, type || 'ok');
        } else if (typeof console !== 'undefined') {
            console.log('[apple-home]', message);
        }
    }

    function apiBase() {
        try {
            return INGRESS_BASE + 'api/apple-home/';
        } catch (e) {
            return window.location.pathname.replace(/\/[^/]*$/, '/') + 'api/apple-home/';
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
            var parseError = null;
            try { data = await response.json(); } catch (e) { parseError = e; data = null; }
            if (!response.ok) {
                var message = (data && (data.error || data.message)) || ('请求失败（HTTP ' + response.status + '）');
                var error = new Error(message);
                error.status = response.status;
                error.code = data && data.code;
                throw error;
            }
            // 2xx 不等于成功：反代/SSO/维护页可能返回 200 HTML。合法返回必须是
            // JSON 对象；绝不能再用 { ok: true } 兜底把非 JSON 当成成功。
            if (parseError || data === null || typeof data !== 'object' || Array.isArray(data)) {
                var protocolError = new Error(
                    '助手返回了无效响应（HTTP ' + response.status +
                    '）：不是预期的 JSON 对象，请确认 Home Assistant 登录状态与反向代理后重试'
                );
                protocolError.status = response.status;
                protocolError.code = 'invalid_response';
                throw protocolError;
            }
            if (data.ok === false) {
                var dataError = new Error(data.error || data.message || '请求失败');
                dataError.status = response.status;
                dataError.code = data.code;
                throw dataError;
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

    // ------------------------------------------------------------------ 数据

    async function refreshOnce() {
        S.loading = true;
        S.error = null;
        var pairingRevisionAtStart = _pairingRevision;
        render();
        try {
            // 后端: HA 信息(25s)+条目(15s+落盘等待2.5s)+通知(10s)+每个未配对桥二维码(≤8s)。
            // 150s 覆盖常见多桥场景，仍低于 nginx 的 180s。
            var status = await request('status', { timeout: 150000 });
            S.status = status;
            // 配对弹窗打开时若 HomeKit 在后台被重载/重创建，旧 PIN/QR 已作废；
            // 跟随最新 status 同步弹窗内容。但本次 /status 发出后若有写操作
            // 改了配对弹窗（代际变了），这份旧快照不得覆盖/关闭新弹窗。
            if (_pairingRevision === pairingRevisionAtStart
                    && S.modal === 'pairing' && S.pairingEntry
                    && status && Array.isArray(status.entries)) {
                var pairingEntryId = S.pairingEntry.entry_id;
                var freshPairingEntry = status.entries.filter(function (entry) {
                    return entry && entry.entry_id === pairingEntryId;
                })[0];
                if (freshPairingEntry && freshPairingEntry.pairing) {
                    S.pairing = freshPairingEntry.pairing;
                    S.pairingError = null;
                    if (typeof renderModal === 'function') renderModal();
                } else if (freshPairingEntry && freshPairingEntry.pairing_error) {
                    // 通知读取失败 ≠ 桥已配对/通知过期：保留当前 PIN/QR，只显示错误。
                    S.pairingError = String(freshPairingEntry.pairing_error);
                    if (typeof renderModal === 'function') renderModal();
                } else if (freshPairingEntry) {
                    clearPairingState();
                    S.modal = null;
                    if (typeof renderModal === 'function') renderModal();
                    toast('配对状态已更新：当前没有可用的配对通知（可能已配对或通知已过期）', 'warn');
                } else {
                    clearPairingState();
                    S.modal = null;
                    if (typeof renderModal === 'function') renderModal();
                    toast('对应的 HomeKit Bridge 已不存在（可能已在 Home Assistant 中删除）', 'warn');
                }
            }
            if (status.ha_version_ok && status.homekit_available !== false) {
                try {
                    S.openers = await request('openers', { timeout: 25000 });
                    S.openersError = null;
                } catch (e) {
                    S.openers = null;
                    S.openersError = e.message || String(e);
                }
            } else {
                S.openers = null;
                S.openersError = null;
            }
        } catch (e) {
            S.error = e.message || String(e);
        } finally {
            S.loading = false;
            render();
        }
    }

    // 并发刷新去重 + 写后强制续跑。避免旧的延迟 /status 覆盖刚保存的新状态。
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

    function entryById(entryId) {
        var entries = (S.status && S.status.entries) || [];
        for (var i = 0; i < entries.length; i++) {
            if (entries[i].entry_id === entryId) return entries[i];
        }
        return null;
    }

    function pairingSignature(pairing) {
        if (!pairing) return '';
        return String(pairing.pin || '') + '|' + String(pairing.qr_path || '')
            + '|' + String(pairing.qr_data_url || '').slice(0, 80);
    }

    function setPairingState(pairing, entry) {
        _pairingRevision += 1;
        S.pairing = pairing || null;
        S.pairingEntry = entry || null;
        S.pairingError = null;
    }

    function clearPairingState() {
        _pairingRevision += 1;
        S.pairing = null;
        S.pairingEntry = null;
        S.pairingError = null;
    }

    async function openAddBridge() {
        if (S.busy || S.modalBusy) return;
        S.lastFocus = document.activeElement;
        S.busy = true;
        S.modal = 'add-bridge';
        S.modalBusy = true;
        S.modalError = null;
        S.flowId = null;
        S.domainOptions = [];
        S.selectedDomains = new Set();
        render();
        renderModal();
        try {
            // 后端: _require_supported(10+15s) + flow start(30s) = 55s 最坏。
            var result = await request('integration/flow/start', { method: 'POST', body: {}, timeout: 70000 });
            S.flowId = result.flow_id || '';
            S.domainOptions = result.options || [];
            S.selectedDomains = new Set(result.recommended || []);
        } catch (e) {
            S.modalError = e.message || String(e);
        } finally {
            S.busy = false;
            S.modalBusy = false;
            render();
            renderModal();
        }
    }

    async function confirmCreateBridge() {
        if (S.modalBusy || !S.flowId) return;
        var domains = Array.from(S.selectedDomains);
        if (!domains.length) {
            S.modalError = '请至少选择一个要同步到 Apple Home 的域（推荐只勾 cover 开窗器）';
            renderModal();
            return;
        }
        S.modalBusy = true;
        S.modalError = null;
        renderModal();
        try {
            var result = await request('integration/create', {
                method: 'POST',
                body: { flow_id: S.flowId, include_domains: domains },
                // 后端最坏: 25+15+30+30+18+17.5 ≈ 136s；低于 nginx 180s。
                timeout: 160000,
            });
            S.flowId = null;
            setPairingState(result.pairing, result.entry);
            S.modalBusy = false;
            if (S.pairing) {
                S.modal = 'pairing';
                renderModal();
                toast('HomeKit Bridge 已创建，请用 iPhone / iPad 的「家庭」App 扫码配对', 'ok');
                await refreshAfterWrite();
            } else {
                S.modal = null;
                renderModal();
                toast('HomeKit Bridge 已创建；暂未获取到配对通知，请在桥卡片点「刷新配对通知」', 'warn');
                await refreshAfterWrite();
            }
        } catch (e) {
            S.modalBusy = false;
            // 助手已尽力 abort 该 flow；前端不能保留已消费的 flowId 让重试
            // 继续向已结束的 flow 提交（HA 会返回 404）。
            S.flowId = null;
            S.modalError = e.message || String(e);
        } finally {
            S.modalBusy = false;
            renderModal();
            render();
        }
    }

    async function refreshPairing(entryId, reload) {
        if (S.busy || !entryId) return;
        S.busy = true;
        render();
        try {
            var result = await request('integration/pairing/refresh', {
                method: 'POST',
                body: { entry_id: entryId, reload: !!reload },
                // 后端最坏: 25+15+60+18 = 118s；低于 nginx 180s。
                timeout: 145000,
            });
            if (result.pairing) {
                setPairingState(
                    result.pairing,
                    entryById(entryId) || { entry_id: entryId, title: entryId }
                );
                S.modal = 'pairing';
                S.modalBusy = false;
                S.modalError = null;
                renderModal();
                toast('已获取配对二维码，请用 iPhone / iPad 的「家庭」App 扫码', 'ok');
                await refreshAfterWrite();
                renderModal();
            } else {
                toast(reload
                    ? '已重载 HomeKit，但没有新的配对通知（该桥可能已经配对）'
                    : '没有找到配对通知（该桥可能已经配对，或通知已被清理）', 'warn');
            }
        } catch (e) {
            toast(e.message || String(e), 'err');
        } finally {
            S.busy = false;
            render();
        }
    }

    // ---- 高级管理：选项（过滤/模式）、改名、解除配对、删除 ----------------

    function optionDefaults(fields) {
        var values = {};
        (fields || []).forEach(function (field) {
            var d = field["default"];
            var options = field.options || [];
            if (field.type === 'entity') {
                if (field.multiple) {
                    values[field.name] = Array.isArray(d) ? d.slice() : (d ? [d] : []);
                } else {
                    // 与 HA 原生 accessory 步骤一致：没有默认实体时保持未选择，
                    // 不能自动替用户挑第一个实体（可能把错误设备暴露给 HomeKit）。
                    values[field.name] = Array.isArray(d) ? (d[0] || '') : (d || '');
                }
            } else if (field.type === 'multi_select') {
                values[field.name] = Array.isArray(d) ? d.slice() : [];
            } else if (field.type === 'select') {
                values[field.name] = (typeof d === 'string' && d !== '')
                    ? d
                    : (options.length ? options[0].value : '');
            } else if (field.type === 'boolean') {
                values[field.name] = d === true;
            } else if (field.type === 'number') {
                values[field.name] = (d === '' || d == null || !isFinite(Number(d))) ? '' : Number(d);
            } else {
                values[field.name] = d == null ? '' : String(d);
            }
        });
        return values;
    }

    function entityLabel(entityId) {
        var items = (S.openers && S.openers.items) || [];
        for (var i = 0; i < items.length; i++) {
            if (items[i].entity_id === entityId) {
                return (items[i].name || entityId) + ' · ' + entityId;
            }
        }
        return entityId;
    }

    function entityDomainOf(value) {
        return String(value || '').split('.')[0] || '';
    }

    function entityDomainTypeText(value) {
        var names = {
            cover: '开窗器 / 窗帘',
            light: '灯',
            climate: '空调 / 温控',
            switch: '开关',
            fan: '风扇',
            lock: '门锁',
            media_player: '媒体播放器',
            camera: '摄像头',
            sensor: '传感器',
            binary_sensor: '二进制传感器',
            button: '按钮',
            scene: '场景',
            script: '脚本',
            vacuum: '扫地机',
            humidifier: '加湿器',
            water_heater: '热水器',
            alarm_control_panel: '安防',
        };
        var domain = entityDomainOf(value);
        var zh = names[domain] || '';
        return domain ? (domain + (zh ? ' · ' + zh : '')) : '';
    }

    function entityDomainPrefix(value) {
        var domain = entityDomainOf(value);
        return domain ? '[' + domain + '] ' : '';
    }

    function entityDomainIconSvg(domain) {
        var head = '<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" '
            + 'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">';
        var body;
        if (domain === 'cover') {
            body = '<rect x="4" y="4" width="16" height="16" rx="1.5"/><path d="M12 4v16M4 12h16"/>';
        } else if (domain === 'light') {
            body = '<path d="M9 18h6M10 21h4"/><path d="M12 3a6 6 0 0 0-3.7 10.7c.7.6 1.2 1.4 1.2 2.3h5c0-.9.5-1.7 1.2-2.3A6 6 0 0 0 12 3z"/>';
        } else if (domain === 'climate') {
            body = '<rect x="3" y="6" width="18" height="12" rx="2"/><path d="M7 10h10M7 14h6"/>';
        } else if (domain === 'switch') {
            body = '<path d="M12 3v9"/><path d="M7.1 6.6a7 7 0 1 0 9.8 0"/>';
        } else {
            body = '<circle cx="12" cy="12" r="4"/><path d="M12 2v3M12 19v3M4.9 4.9l2.1 2.1M17 17l2.1 2.1M2 12h3M19 12h3M4.9 19.1L7 17M17 7l2.1-2.1"/>';
        }
        return '<span class="apple-entity-icon">' + head + body + '</svg></span>';
    }

    function entityPrimaryName(item) {
        if (item.friendly_name) return String(item.friendly_name);
        var name = String(item.label || item.value || '');
        var suffix = ' (' + String(item.value || '') + ')';
        if (suffix.length > 3 && name.slice(-suffix.length) === suffix) {
            name = name.slice(0, -suffix.length);
        }
        return name;
    }

    function entitySecondaryText(item) {
        var parts = [];
        if (item.area_name) parts.push(String(item.area_name));
        if (item.device_name) parts.push(String(item.device_name));
        return parts.length ? parts.join(' › ') : String(item.value || '');
    }

    function entityPickerHtml(field, selectedValues, fieldLabel) {
        var options = field.options || [];
        var byValue = {};
        options.forEach(function (item) { byValue[String(item.value)] = item; });
        var selected = Array.isArray(selectedValues) ? selectedValues : [];
        var cards = selected.map(function (value) {
            var item = byValue[String(value)] || { value: String(value), label: String(value) };
            var name = entityPrimaryName(item);
            return '<div class="apple-entity-card">' +
                entityDomainIconSvg(entityDomainOf(item.value)) +
                '<span class="apple-entity-copy">' +
                    '<span class="apple-entity-name">' + esc(name) + '</span>' +
                    '<span class="apple-entity-sub">' + esc(entitySecondaryText(item)) + '</span>' +
                '</span>' +
                '<span class="apple-entity-type">' + esc(entityDomainTypeText(item.value)) + '</span>' +
                '<button type="button" class="apple-entity-remove" data-apple-action="remove-entity"' +
                    ' data-field-name="' + esc(field.name) + '" data-entity-id="' + esc(item.value) + '"' +
                    ' aria-label="移除 ' + esc(name) + '">×</button>' +
            '</div>';
        }).join('');
        var remaining = options.filter(function (item) {
            return selected.indexOf(item.value) < 0;
        });
        var addHtml = '';
        if (remaining.length) {
            addHtml = '<select class="oc-select apple-entity-add" data-apple-entity-add="1"' +
                ' data-field-name="' + esc(field.name) + '">' +
                '<option value="">＋ 添加实体…</option>' +
                remaining.map(function (item) {
                    var text = entityDomainPrefix(item.value) + entityPrimaryName(item) +
                        ' · ' + entityDomainTypeText(item.value);
                    return '<option value="' + esc(item.value) + '">' + esc(text) + '</option>';
                }).join('') +
            '</select>';
        }
        return '<div class="apple-option-label">' + esc(fieldLabel) +
            '（已选 ' + selected.length + ' 个）</div>' +
            '<div class="apple-entity-picker">' +
                (cards || '<div class="apple-entity-empty">还未选择实体。</div>') +
            '</div>' + addHtml;
    }

    function optionLabel(field, value) {
        if (field.name === 'mode') {
            if (value === 'bridge') return '桥模式（bridge，多配件）';
            if (value === 'accessory') return '单配件模式（accessory）';
        }
        if (field.name === 'include_exclude_mode') {
            if (value === 'include') return '包含所选的实体（include）';
            if (value === 'exclude') return '排除所选的实体（exclude）';
        }
        var nativeValueLabels = {
            automatic: '自动（推荐）',
            thermostat: '恒温器（Thermostat）',
            heater_cooler: '空调（HeaterCooler）',
            standard: '标准',
            secure_video: '安全视频',
        };
        if (nativeValueLabels[value]) return nativeValueLabels[value];
        var options = field.options || [];
        for (var i = 0; i < options.length; i++) {
            if (options[i].value === value) return options[i].label || value;
        }
        return value;
    }

    async function openEditOptions(entryId) {
        if (S.busy || S.modalBusy) return;
        S.lastFocus = document.activeElement;
        S.busy = true;
        S.modal = 'options';
        S.modalBusy = true;
        S.modalError = null;
        S.optionEntryId = entryId;
        S.optionFlowId = null;
        S.optionStepId = '';
        S.optionFields = [];
        S.optionValues = {};
        render();
        renderModal();
        try {
            var result = await request('options/flow/start', {
                // 后端最坏: 25+15+30 = 70s；低于 nginx 180s。
                method: 'POST', body: { entry_id: entryId }, timeout: 90000,
            });
            S.optionFlowId = result.flow_id || '';
            S.optionStepId = result.step_id || '';
            S.optionFields = result.fields || [];
            S.optionValues = optionDefaults(S.optionFields);
            S.optionRemovedTriggers = result.removed_trigger_devices || [];
            S.optionRemovedAggregates = result.removed_aggregate_entities || [];
        } catch (e) {
            S.modalError = e.message || String(e);
        } finally {
            S.busy = false;
            S.modalBusy = false;
            render();
            renderModal();
        }
    }

    async function submitOptions() {
        if (S.modalBusy || !S.optionFlowId || !S.optionStepId) return;
        var oldEntryForPairing = entryById(S.optionEntryId);
        var oldPairingSignature = pairingSignature(
            oldEntryForPairing && oldEntryForPairing.pairing
        );
        // 与 HA 原生配置流程一致：空步骤/空选项字段也是合法的一步（用户点
        // “下一步”就是提交 {} 或 []，HA 才会进入下一步）。这里必须提交全部
        // 已识别字段（包括渲染层因 options=[] 没显示出来的多选空值），不能因
        // 页面没有可渲染输入框就阻止提交。
        var collected = collectOptionValues(S.optionFields, S.optionValues);
        if (!collected.ok) {
            S.modalError = collected.error;
            renderModal();
            return;
        }
        var values = collected.values;
        if (S.optionStepId === 'init' && !values.mode) {
            S.modalError = '请选择 HomeKit 模式';
            renderModal();
            return;
        }
        if (S.optionStepId === 'accessory' && !values.entities) {
            S.modalError = '请选择一个要作为单配件暴露的实体';
            renderModal();
            return;
        }
        S.modalBusy = true;
        S.modalError = null;
        renderModal();
        try {
            var result = await request('options/flow/advance', {
                method: 'POST',
                body: {
                    entry_id: S.optionEntryId,
                    flow_id: S.optionFlowId,
                    step_id: S.optionStepId,
                    values: values,
                },
                // 后端最坏: 25+15+30+12(重载等待)+15(标签)+12(触发器探测上限)
                // +3(配对通知短轮询) ≈ 112s（二维码抓取有独立 8s 预算）。
                timeout: 140000,
            });
            if (result.done) {
                S.optionFlowId = null;
                S.optionFields = [];
                S.optionValues = {};
                S.modal = null;
                S.modalBusy = false;
                // HomeKit reload 会让旧二维码立即作废；先撤下旧图，避免用户扫旧码。
                var savedEntry = entryById(S.optionEntryId);
                if (savedEntry) {
                    savedEntry.pairing = null;
                    savedEntry.pairing_error = null;
                }
                var pairingStatus = result.pairing_status || '';
                var saveMessage = 'HomeKit Bridge 设置已保存，正在等待 HomeKit 重载并刷新配对信息…';
                var saveToastType = 'ok';
                if (pairingStatus === 'available') {
                    saveMessage = 'HomeKit Bridge 设置已保存，已生成新的配对二维码 / PIN';
                } else if (pairingStatus === 'paired') {
                    saveMessage = 'HomeKit Bridge 设置已保存（该桥已配对，无需重新扫码）';
                } else if (pairingStatus === 'read_failed') {
                    saveMessage = 'HomeKit Bridge 设置已保存；读取新的配对通知失败，请在桥卡片重试刷新';
                    saveToastType = 'warn';
                } else if (pairingStatus === 'no_notification') {
                    saveMessage = 'HomeKit Bridge 设置已保存；暂未读取到新的配对通知，可稍后点「刷新配对通知」';
                    saveToastType = 'warn';
                } else if (pairingStatus === 'unknown') {
                    saveMessage = 'HomeKit Bridge 设置已保存；无法确认配对状态，可稍后刷新配对通知';
                    saveToastType = 'warn';
                } else if (pairingStatus === 'skipped') {
                    saveMessage = 'HomeKit Bridge 设置已保存';
                }
                toast(saveMessage, saveToastType);
                render();
                await refreshAfterWrite();
                var freshEntry = entryById(S.optionEntryId);
                if (oldPairingSignature
                        && pairingSignature(freshEntry && freshEntry.pairing) === oldPairingSignature) {
                    // 极端情况下 HA reload 比后端等待更慢：再给一次机会刷新。
                    await new Promise(function (resolve) { setTimeout(resolve, 1500); });
                    await refreshAfterWrite();
                }
            } else {
                S.optionStepId = result.step_id || '';
                S.optionFields = result.fields || [];
                S.optionValues = optionDefaults(S.optionFields);
                S.optionRemovedTriggers = result.removed_trigger_devices || [];
            S.optionRemovedAggregates = result.removed_aggregate_entities || [];
                S.modalBusy = false;
            }
        } catch (e) {
            S.modalBusy = false;
            if (e && (e.code === 'options_flow_expired' || e.code === 'options_flow_aborted')) {
                // flow 已过期/结束：保留死 flowId 只会反复 404，清掉并引导重开。
                S.optionFlowId = null;
                S.optionStepId = '';
                S.optionFields = [];
                S.optionValues = {};
                S.optionRemovedTriggers = [];
                S.optionRemovedAggregates = [];
                S.modalError = (e.message || 'HomeKit 选项编辑流程已过期') + '；请关闭后重新打开「编辑过滤与模式」';
            } else {
                // 普通字段校验错误：flow 仍有效，原位保留让用户修正后重试。
                S.modalError = e.message || String(e);
            }
        } finally {
            S.modalBusy = false;
            renderModal();
            render();
        }
    }

    function openRenameBridge(entryId) {
        if (S.busy || S.modalBusy) return;
        var entry = entryById(entryId);
        if (!entry) return;
        S.lastFocus = document.activeElement;
        S.renameEntryId = entryId;
        S.renameValue = entry.name || entry.title || '';
        S.modal = 'rename';
        S.modalBusy = false;
        S.modalError = null;
        renderModal();
    }

    async function confirmRenameBridge() {
        if (S.modalBusy || !S.renameEntryId) return;
        var name = String(S.renameValue || '').trim();
        if (!name) {
            S.modalError = '请输入新名称';
            renderModal();
            return;
        }
        S.modalBusy = true;
        S.modalError = null;
        renderModal();
        try {
            var result = await request('integration/rename', {
                method: 'POST',
                body: { entry_id: S.renameEntryId, name: name },
                // 后端最坏: 25+15+10+2.5 ≈ 53s；低于 nginx 180s。
                timeout: 75000,
            });
            S.modal = null;
            S.modalBusy = false;
            toast('桥名称已改为「' + (result.name || name) + '」，HomeKit 会重载', 'ok');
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

    function openDanger(action, entryId) {
        if (S.busy || S.modalBusy) return;
        var entry = entryById(entryId);
        if (!entry) return;
        S.lastFocus = document.activeElement;
        S.dangerAction = action;
        S.dangerEntry = entry;
        S.modal = 'danger';
        S.modalBusy = false;
        S.modalError = null;
        renderModal();
    }

    async function confirmDanger() {
        if (S.modalBusy || !S.dangerAction || !S.dangerEntry) return;
        var action = S.dangerAction;
        var entryId = S.dangerEntry.entry_id;
        S.modalBusy = true;
        S.modalError = null;
        renderModal();
        try {
            if (action === 'unpair') {
                var res = await request('integration/unpair', {
                    // 后端最坏: 25+15+60+18 = 118s；低于 nginx 180s。
                    method: 'POST', body: { entry_id: entryId }, timeout: 145000,
                });
                S.modal = null;
                S.modalBusy = false;
                if (res.pairing) {
                    setPairingState(
                        res.pairing,
                        entryById(entryId) || { entry_id: entryId, title: entryId }
                    );
                    S.modal = 'pairing';
                    renderModal();
                    toast('已解除 Apple 家庭配对，并生成新的配对二维码', 'ok');
                } else {
                    toast('已请求解除配对；暂未获取到新配对通知，请点「刷新配对通知」', 'warn');
                }
                await refreshAfterWrite();
            } else if (action === 'delete') {
                await request('integration/delete', {
                    // 后端最坏: 25+15+30 = 70s；低于 nginx 180s。
                    method: 'POST', body: { entry_id: entryId }, timeout: 90000,
                });
                S.modal = null;
                S.modalBusy = false;
                toast('HomeKit Bridge 已删除', 'ok');
                await refreshAfterWrite();
            }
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
            else if (s.homekit_available === false) { pillClass = 'oc-pill-warn'; pillText = 'HomeKit 不可用'; }
            else if ((s.entries || []).length) { pillClass = 'oc-pill-ok'; pillText = '已有 ' + (s.entries || []).length + ' 个桥'; }
            else { pillClass = 'oc-pill-neutral'; pillText = '可创建桥'; }
        }
        return '' +
            '<div class="card oc-hero">' +
                '<div class="oc-hero-main">' +
                    '<div class="oc-eyebrow">APPLE HOME · HOMEKIT BRIDGE</div>' +
                    '<h2 class="oc-title">Apple Home</h2>' +
                    '<p class="oc-sub">通过 Home Assistant 内置 HomeKit Bridge，把慧尖开窗器本地接入 Apple 家庭 App / Siri。</p>' +
                '</div>' +
                '<span class="oc-pill ' + pillClass + '">' + esc(pillText) + '</span>' +
            '</div>';
    }

    function heroBannerHtml() {
        if (!S.error) return '';
        return '<div class="oc-warn">读取 Apple Home 状态失败：' + esc(S.error) +
            ' <button class="btn btn-ghost btn-sm" data-apple-action="refresh">重试</button></div>';
    }

    function gateHtml() {
        var s = S.status || {};
        return '<div class="card oc-card">' +
            '<div class="oc-card-title">Apple Home</div>' +
            '<p class="oc-p">HomeKit Bridge 需要 Home Assistant <b>' + esc(s.min_ha_version || '2026.3.0') + '</b> 或更高版本；当前 HA ' +
            esc(s.ha_version || '未知') + '。</p></div>';
    }

    function statusCardHtml() {
        var s = S.status;
        var entries = s.entries || [];
        return '' +
            '<div class="card oc-card oc-status-card">' +
                '<div class="oc-card-head">' +
                    '<div class="oc-card-title">Apple Home · 状态</div>' +
                    '<button class="btn btn-ghost btn-sm" data-apple-action="refresh"' + ((S.busy || S.loading) ? ' disabled' : '') + '>刷新</button>' +
                '</div>' +
                '<div class="oc-kv">' +
                    '<div class="oc-kv-row"><span class="oc-k">Home Assistant</span><span class="oc-v">' + esc(s.ha_version || '未知') +
                        '<span class="oc-ok">✓ 满足 ≥ ' + esc(s.min_ha_version || '2026.3.0') + '</span></span></div>' +
                    '<div class="oc-kv-row"><span class="oc-k">HomeKit Bridge</span><span class="oc-v">' +
                        (s.homekit_available === false ? '<span class="oc-warn-inline">组件与配置入口均不可用</span>' : '内置可用') +
                    '</span></div>' +
                    '<div class="oc-kv-row"><span class="oc-k">已有 Bridge</span><span class="oc-v">' +
                        (entries.length ? entries.length + ' 个（成功配对需在家庭 App 完成）' : '尚未创建') + '</span></div>' +
                '</div>' +
            '</div>';
    }

    function onboardingCardHtml() {
        return '' +
            '<div class="card oc-card">' +
                '<div class="oc-card-title">第一步 · 创建 Apple Home Bridge</div>' +
                '<p class="oc-p">当前 HA 还没有 HomeKit Bridge。点下方按钮会调用 HA 内置 HomeKit 配置流程创建桥，' +
                    '默认只同步 <b>cover（开窗器）</b>；创建后本页会立即显示配对二维码和 PIN。</p>' +
                '<ul class="oc-bullets">' +
                    '<li><b>完全本地</b>：走 HomeKit HAP / mDNS，不用涂鸦、华为云或任何 Apple 账号；断网也可控。</li>' +
                    '<li><b>远程控制 / 自动化</b>需要 Apple 家庭中枢（HomePod、Apple TV 等）。</li>' +
                    '<li>Apple 家庭里只同步 <b>开 / 关 / 停 / 位置</b>（按机型能力）；<b>内倒、速度、力度、电量不同步</b>。</li>' +
                    '<li>Apple 家庭最多约 150 个 accessory；HA 主机需允许 <b>UDP 5353</b> 与桥端口（默认从 TCP 21064 起）。</li>' +
                '</ul>' +
                '<div class="oc-btnrow">' +
                    '<button class="btn btn-primary btn-sm" data-apple-action="add-bridge"' + ((S.busy || S.loading) ? ' disabled' : '') + '>创建 HomeKit Bridge</button>' +
                '</div>' +
                '<p class="oc-hint">创建后还需要在 iPhone / iPad 的「家庭」App 里扫码添加配件；扫码这一步无法由 Web 代替。</p>' +
            '</div>';
    }

    function pairingBlockHtml(pairing, entry) {
        if (!pairing) return '';
        var name = (entry && (entry.name || entry.title)) || 'HomeKit Bridge';
        var pin = pairing.pin || '';
        var qrSrc = pairing.qr_data_url || pairing.qr_path;
        var qrHtml;
        if (qrSrc) {
            // 后端直连/Supervisor 都拿不到图时（容器网络不可达 HA Core），
            // qr_path 是 HA 配对通知里的同源相对地址；页面 origin 就是 HA，
            // <img> 可直接使用 HA 登录态拿到原图。只在回退时带 data 标记。
            var browserFallback = !pairing.qr_data_url;
            qrHtml = '<div class="apple-qr-center"><img class="apple-qr-img" src="' + esc(qrSrc) +
                '" alt="Apple 家庭配对二维码"' +
                (browserFallback ? ' data-apple-qr-browser="1"' : '') + '></div>' +
                (browserFallback
                    ? '<p class="oc-hint" data-apple-qr-fallback hidden>二维码图像未显示？请用下面 PIN 在「家庭」App 里手动输入配对码。</p>'
                    : '');
        } else {
            qrHtml = '<div class="oc-warn">HA 暂未返回二维码图像；请用下面的 PIN 在「家庭」App 里手动输入配对码。</div>' +
                (pairing.qr_error
                    ? '<p class="oc-hint">二维码获取诊断：' + esc(pairing.qr_error) + '</p>'
                    : '');
        }
        return '' +
            '<div class="apple-pin-row"><span class="oc-muted">配对码</span>' +
                '<span class="apple-pin">' + esc(pin || '—') + '</span></div>' +
            qrHtml +
            '<ol class="oc-steps">' +
                '<li><b>同一局域网</b>：让 iPhone / iPad 与 HA 主机连在同一个 Wi-Fi / 局域网（跨 VLAN 需额外放行 mDNS）。</li>' +
                '<li><b>打开「家庭」App</b>：右上角 + → 添加配件 → 扫描上面的二维码；或选择手动输入配对码，填 <b>' + esc(pin || 'PIN') + '</b>。</li>' +
                '<li>按提示把 <b>' + esc(name) + '</b> 加入家庭。若提示未找到，确认 HomeKit Bridge 为 loaded，且 HA 主机 UDP 5353 与桥端口可达。</li>' +
            '</ol>';
    }

    // 浏览器 <img> 加载同源 HA 原图失败时，显式退回到 PIN 指引，不留下破图。
    function hydratePairingQr(root) {
        var scope = root || document;
        var imgs = scope.querySelectorAll ? scope.querySelectorAll('img[data-apple-qr-browser]') : [];
        Array.prototype.forEach.call(imgs, function (img) {
            if (img.getAttribute('data-apple-qr-bound') === '1') return;
            img.setAttribute('data-apple-qr-bound', '1');
            var center = img.closest ? img.closest('.apple-qr-center') : null;
            var fallback = center && center.nextElementSibling;
            function failed() {
                img.hidden = true;
                if (fallback && fallback.hasAttribute
                        && fallback.hasAttribute('data-apple-qr-fallback')) {
                    fallback.hidden = false;
                }
            }
            img.addEventListener('error', failed);
            if (img.complete && img.naturalWidth === 0) failed();
        });
    }

    function bridgesCardHtml() {
        var entries = (S.status && S.status.entries) || [];
        var anyCover = entries.some(function (entry) {
            return entry.covers_included === true || entry.openers_included === true;
        });
        var anyOpener = entries.some(function (entry) { return entry.openers_included === true; });
        var anyOpenerKnown = entries.some(function (entry) {
            return entry.filter_synced !== false && typeof entry.openers_included === 'boolean';
        });
        var anyFilterUnknown = entries.some(function (entry) { return entry.filter_synced === false; });
        var blocks = entries.map(function (entry) {
            var title = entry.name || entry.title || 'HomeKit Bridge';
            var yamlManaged = !!entry.yaml_managed || entry.source === 'import';
            var filterSynced = entry.filter_synced !== false;
            var domains = Array.isArray(entry.effective_domains)
                ? entry.effective_domains
                : (entry.include_domains || []);
            var domainText = !filterSynced
                ? 'Home Assistant 正在写入配置…'
                : (domains.length ? domains.join(', ') : '未读取到（旧配置或默认筛选）');
            var modeText = !filterSynced
                ? '同步中…'
                : (entry.homekit_mode === 'accessory'
                    ? '单配件（accessory）'
                    : (entry.homekit_mode === 'bridge' ? '桥（bridge）' : '未读取（旧配置）'));
            var filterText;
            if (!filterSynced) {
                filterText = '同步中…';
            } else {
                var filterParts = [];
                var incEntities = (entry.include_entities || []).length;
                var incGlobs = (entry.include_entity_globs || []).length;
                var excEntities = (entry.exclude_entities || []).length;
                var excGlobs = (entry.exclude_entity_globs || []).length;
                if (incEntities || incGlobs) {
                    var incParts = [];
                    if (incEntities) incParts.push(incEntities + ' 个实体');
                    if (incGlobs) incParts.push(incGlobs + ' 条通配');
                    filterParts.push('包含 ' + incParts.join(' + '));
                }
                if (excEntities || excGlobs) {
                    var excParts = [];
                    if (excEntities) excParts.push(excEntities + ' 个实体');
                    if (excGlobs) excParts.push(excGlobs + ' 条通配');
                    filterParts.push('排除 ' + excParts.join(' + '));
                }
                filterText = filterParts.length ? filterParts.join('；') : '按域全部';
            }
            var coverBadge = !filterSynced
                ? '<span class="oc-muted">配置同步中…</span>'
                : (entry.covers_included === true
                    ? '<span class="oc-tag">已包含 cover</span>'
                    : (entry.covers_included === false
                        ? '<span class="oc-warn-inline">未包含 cover</span>'
                        : '<span class="oc-muted">cover 状态未知</span>'));
            var openerBadge = '';
            if (filterSynced && typeof entry.openers_included === 'boolean') {
                if (entry.openers_included) {
                    openerBadge = '<span class="oc-tag">已包含慧尖开窗器' +
                        (typeof entry.openers_included_count === 'number'
                            ? ' ' + entry.openers_included_count + ' 台' : '') + '</span>';
                } else {
                    openerBadge = '<span class="oc-warn-inline">未包含慧尖开窗器</span>';
                }
            }
            var openerText;
            if (!filterSynced) {
                openerText = '同步中…';
            } else if (typeof entry.openers_included !== 'boolean') {
                openerText = '未读取（旧配置或注册表不可用）';
            } else if (entry.openers_included) {
                openerText = '已包含 ' +
                    (typeof entry.openers_included_count === 'number' ? entry.openers_included_count : '—') +
                    ' / 共 ' +
                    (typeof entry.openers_total === 'number' ? entry.openers_total : '—') + ' 台';
            } else {
                openerText = '未包含' +
                    (typeof entry.openers_total === 'number'
                        ? '（本机共 ' + entry.openers_total + ' 台）' : '');
            }
            var sourceBadge = yamlManaged ? '<span class="oc-tag">YAML 管理</span>' : '';
            var html = '' +
                '<div class="apple-bridge-block">' +
                    '<div class="apple-bridge-title"><b>' + esc(title) + '</b>' + sourceBadge + coverBadge + openerBadge +
                        '<span class="oc-muted">' + esc(entry.state || 'unknown') + (entry.port ? ' · 端口 ' + esc(entry.port) : '') + '</span></div>' +
                    '<div class="oc-kv">' +
                        '<div class="oc-kv-row"><span class="oc-k">条目</span><span class="oc-v"><code>' + esc(entry.title || '') + '</code></span></div>' +
                        '<div class="oc-kv-row"><span class="oc-k">同步域</span><span class="oc-v">' + esc(domainText) + '</span></div>' +
                        '<div class="oc-kv-row"><span class="oc-k">模式</span><span class="oc-v">' + esc(modeText) + '</span></div>' +
                        '<div class="oc-kv-row"><span class="oc-k">实体过滤</span><span class="oc-v">' + esc(filterText) + '</span></div>' +
                        '<div class="oc-kv-row"><span class="oc-k">慧尖开窗器</span><span class="oc-v">' + esc(openerText) + '</span></div>' +
                    '</div>';
            if (entry.pairing) {
                html += pairingBlockHtml(entry.pairing, entry);
            } else {
                html += '' +
                    '<div class="apple-bridge-actions">' +
                        '<button class="btn btn-primary btn-sm" data-apple-action="refresh-pairing" data-entry-id="' + esc(entry.entry_id) + '">刷新配对通知</button>' +
                        '<button class="btn btn-ghost btn-sm" data-apple-action="reload-pairing" data-entry-id="' + esc(entry.entry_id) + '">重发配对通知（仅未配对桥）</button>' +
                    '</div>' +
                    '<p class="oc-hint">只有尚未配对的桥才有配对二维码 / PIN；已配对的桥不会再显示通知。重发会重载该 HomeKit 条目，仅对未配对桥有效。</p>';
            }
            if (entry.pairing_error) {
                html += '<div class="oc-warn">读取配对通知失败：' + esc(entry.pairing_error) + '</div>';
            }
            if (yamlManaged) {
                html += '' +
                    '<div class="apple-manage-label">YAML 管理</div>' +
                    '<p class="oc-hint apple-yaml-note">该桥由 YAML（<code>configuration.yaml</code> 的 <code>homekit:</code>）管理，' +
                        '无法在 Web 中改名、解除配对、删除或编辑过滤；请在 YAML 中修改后重新加载 Home Assistant。</p>';
            } else {
                html += '' +
                    '<div class="apple-manage-label">高级管理</div>' +
                    '<div class="apple-bridge-actions">' +
                        '<button class="btn btn-ghost btn-sm" data-apple-action="edit-options" data-entry-id="' + esc(entry.entry_id) + '">编辑过滤与模式</button>' +
                        '<button class="btn btn-ghost btn-sm" data-apple-action="rename" data-entry-id="' + esc(entry.entry_id) + '">修改桥名称</button>' +
                        '<button class="btn btn-ghost btn-sm" data-apple-action="unpair" data-entry-id="' + esc(entry.entry_id) + '">解除 Apple 家庭配对</button>' +
                        '<button class="btn btn-ghost btn-sm" data-apple-action="delete" data-entry-id="' + esc(entry.entry_id) + '">删除 HomeKit Bridge</button>' +
                    '</div>';
            }
            html += '</div>';
            return html;
        }).join('');
        var extra = '';
        if (!anyFilterUnknown) {
            var warningHtml = '';
            if (anyCover && !anyOpener && anyOpenerKnown) {
                warningHtml = '当前 HomeKit Bridge 已包含 <b>cover</b>，但没有包含 <b>慧尖开窗器</b>' +
                    '（可能只桥接了其他品牌的窗帘 / 开窗器）；慧尖开窗器不会出现在 Apple 家庭。' +
                    '点该桥的「编辑过滤与模式」把慧尖开窗器的 cover 实体加进去，或者新建一个只包含慧尖开窗器的专用桥。';
            } else if (!anyCover) {
                warningHtml = '当前 HomeKit Bridge 的同步域（<code>include_domains</code> / ' +
                    '<code>include_entity_globs</code> / <code>include_entities</code>）里没有看到 <b>cover</b>；' +
                    '慧尖开窗器不会出现在 Apple 家庭。点该桥的「编辑过滤与模式」把 cover 加进去，' +
                    '或者新建一个只包含 cover 的专用桥。';
            }
            if (warningHtml) {
                extra = '' +
                    '<div class="oc-warn">' + warningHtml + '</div>' +
                    '<div class="oc-btnrow">' +
                        '<button class="btn btn-primary btn-sm" data-apple-action="add-bridge"' + ((S.busy || S.loading) ? ' disabled' : '') + '>新建仅含 cover 的 Bridge</button>' +
                    '</div>' +
                    '<p class="oc-hint">新建第二个桥不会修改原桥，Apple 家庭里会多一个桥；端口会由 HA 自动分配下一个空闲端口。</p>';
            }
        }
        return '' +
            '<div class="card oc-card">' +
                '<div class="oc-card-head">' +
                    '<div class="oc-card-title">Apple Home Bridge<span class="oc-tag">' + entries.length + ' 个</span></div>' +
                '</div>' +
                blocks + extra +
            '</div>';
    }

    function openersCardHtml() {
        if (!S.openers) {
            return '<div class="card oc-card"><div class="oc-card-title">本机慧尖开窗器</div>' +
                '<p class="oc-p">' + (S.openersError ? '读取开窗器失败：' + esc(S.openersError) : '正在读取慧尖开窗器…') + '</p></div>';
        }
        var items = S.openers.items || [];
        var rows = items.map(function (item) {
            var position = (item.position == null) ? '' : ' · 位置 ' + item.position + '%';
            return '<div class="apple-opener-row"><b>' + esc(item.name || item.entity_id) + '</b>' +
                '<code>' + esc(item.entity_id) + '</code>' +
                '<span class="oc-muted">' + esc(item.state || 'unknown') + esc(position) + '</span></div>';
        }).join('');
        return '' +
            '<div class="card oc-card">' +
                '<div class="oc-card-title">本机慧尖开窗器<span class="oc-tag">' + items.length + ' 台</span></div>' +
                '<p class="oc-p">以下开窗器都是慧尖集成提供的 <code>cover</code> 实体。只有 HomeKit Bridge 的同步域包含 <b>cover</b> 时，它们才会出现在 Apple 家庭。</p>' +
                (rows ? '<div class="apple-openers">' + rows + '</div>' : '<div class="oc-empty">没有检测到慧尖开窗器实体。</div>') +
            '</div>';
    }

    function boundaryCardHtml() {
        return '' +
            '<div class="card oc-card">' +
                '<div class="oc-card-title">Apple Home 能力边界</div>' +
                '<ul class="oc-bullets">' +
                    '<li><b>本地：</b>HAP / mDNS，不用云账号；HA 主机与 iPhone/iPad 需同一局域网，放行 UDP 5353 与桥端口（默认 TCP 21064 起）。</li>' +
                    '<li><b>远程 / 自动化：</b>需要 Apple 家庭中枢（HomePod / Apple TV）；HA 侧仍可在局域网控制。</li>' +
                    '<li><b>能力：</b>Apple 家庭只同步开 / 关 / 停 / 位置（按机型）；<b>内倒、速度、力度、电量不同步</b>。</li>' +
                    '<li><b>形态：</b>慧尖 cover 的 HA device_class 是 <code>curtain</code>，在 Apple 家庭里显示为窗帘形态（不是 Window 配件）；如果你的 homekit 配置没有自定义过滤，这是 HomeKit 的默认映射。</li>' +
                    '<li><b>规模：</b>每个 HomeKit Bridge 最多约 150 个 accessory；当前本机开窗器 ' + ((S.openers && S.openers.total) || '—') + ' 台。</li>' +
                '</ul>' +
                   '<p class="oc-hint">HomeKit Bridge 由 Home Assistant 内置集成提供；本页不安装第三方源码、不改慧尖固件。</p>' +
                   '<details class="oc-details" style="margin-top:8px"><summary>高级 / 故障排查（HA 集成页面备用）</summary>' +
                       '<p class="oc-hint">常规创建、域/实体过滤、模式、改名、解除配对、删除桥都可在本页完成。' +
                           '只有 YAML 管理的 HomeKit 条目、端口修改、或 HA 的 HomeKit 集成本身异常时，才需要打开 HA 集成页面。</p>' +
                       '<button class="btn btn-ghost btn-sm" data-apple-action="open-integrations">打开 HA 集成页面（备用）</button>' +
                   '</details>' +
               '</div>';
    }

    function render() {
        var root = document.getElementById('appleRoot');
        if (!root) return;
        var html = heroHtml();
        if (!S.status) {
            if (S.error) {
                html += heroBannerHtml();
            } else {
                html += '<div class="card oc-card"><div class="oc-loading"><span class="oc-spinner"></span>正在检测 Apple Home / HomeKit Bridge…</div></div>';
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
        html += statusCardHtml();
        if (s.homekit_available === false) {
            html += '<div class="card oc-card"><div class="oc-card-title">HomeKit Bridge 不可用</div>' +
                '<p class="oc-p">当前 HA 既没有加载 <code>homekit</code> 组件，也没有可用的 HomeKit 配置入口。请确认 HA 已安装 HomeKit 集成并重启后重试。</p>' +
                '<div class="oc-btnrow"><button class="btn btn-ghost btn-sm" data-apple-action="refresh">刷新</button>' +
                '<button class="btn btn-ghost btn-sm" data-apple-action="open-integrations">打开 HA 集成页面</button></div></div>';
            root.innerHTML = html;
            return;
        }
        var entries = s.entries || [];
        if (!entries.length) {
            html += onboardingCardHtml();
        } else {
            html += bridgesCardHtml();
            html += openersCardHtml();
            html += boundaryCardHtml();
        }
        root.innerHTML = html;
        hydratePairingQr(root);
    }

    // ------------------------------------------------------------------ 弹窗

    function optionFieldLabel(field) {
        var name = field && field.name;
        var fieldLabels = {
            mode: 'HomeKit 模式',
            include_exclude_mode: '包含 / 排除方式',
            domains: '同步域',
            entities: (field && field.type === 'entity' && !field.multiple) ? '单配件实体' : '实体（可多选）',
            devices: '高级：设备自动化触发器设备（不是要桥接的产品）',
            camera_copy: '支持视频复制（cameras with copy）',
            camera_audio: '支持音频（cameras with audio）',
            camera_mode: '摄像头模式',
        };
        if (fieldLabels[name]) return fieldLabels[name];
        if (field && field.label) return field.label;
        return name || '';
    }

    // HA 2026.12.x 的 selector 字段（select/boolean/number/text）与旧 type 字段
    // 归一化后只会有这些类型；无法渲染的字段不参与提交。
    function optionFieldRenderable(field) {
        if (!field || !field.name) return false;
        var type = field.type || 'text';
        if (type === 'select' || type === 'multi_select' || type === 'entity') {
            return !!(field.options && field.options.length);
        }
        return type === 'boolean' || type === 'number' || type === 'text' || type === 'string';
    }

    function optionFieldsRenderable(fields) {
        return (fields || []).filter(optionFieldRenderable);
    }

    function optionFieldHtml(field) {
        var name = field.name;
        var value = S.optionValues[name];
        var isArray = field.type === 'multi_select' || (field.type === 'entity' && field.multiple);
        var selected = isArray ? (Array.isArray(value) ? value : []) : value;
        var fieldLabel = optionFieldLabel(field);
        if (field.type === 'entity' && field.multiple) {
            return entityPickerHtml(field, selected, fieldLabel);
        }
        if (field.type === 'boolean') {
            var checked = value === true || value === 'true';
            return '<label class="apple-domain apple-option-check">' +
                '<input type="checkbox" data-apple-change="option" data-field-name="' + esc(name) + '"' +
                (checked ? ' checked' : '') + '>' +
                '<span>' + esc(fieldLabel) + '</span>' +
                '</label>';
        }
        if (field.type === 'number') {
            var numberAttrs = '';
            if (typeof field.min === 'number') numberAttrs += ' min="' + esc(field.min) + '"';
            if (typeof field.max === 'number') numberAttrs += ' max="' + esc(field.max) + '"';
            if (typeof field.step === 'number' || field.step === 'any') {
                numberAttrs += ' step="' + esc(field.step) + '"';
            }
            return '<div class="apple-option-label">' + esc(fieldLabel) + '</div>' +
                '<input class="oc-select ty-key-input" type="number" data-apple-change="option"' +
                ' data-field-name="' + esc(name) + '" value="' +
                esc(selected == null ? '' : String(selected)) + '"' + numberAttrs + '>';
        }
        if (field.type === 'text' || field.type === 'string') {
            var textValue = selected == null ? '' : String(selected);
            if (field.multiline) {
                return '<div class="apple-option-label">' + esc(fieldLabel) + '</div>' +
                    '<textarea class="oc-select ty-key-input" rows="3" data-apple-change="option"' +
                    ' data-field-name="' + esc(name) + '">' + esc(textValue) + '</textarea>';
            }
            var allowedInputTypes = ['text', 'search', 'email', 'url', 'tel', 'number', 'password'];
            var inputType = allowedInputTypes.indexOf(field.input_type) >= 0 ? field.input_type : 'text';
            return '<div class="apple-option-label">' + esc(fieldLabel) + '</div>' +
                '<input class="oc-select ty-key-input" type="' + esc(inputType) +
                '" data-apple-change="option" data-field-name="' + esc(name) +
                '" value="' + esc(textValue) + '">';
        }
        if (field.type === 'select' || (field.type === 'entity' && !field.multiple)) {
            var opts = (field.options || []).map(function (item) {
                var label = field.type === 'entity'
                    ? entityDomainPrefix(item.value) + (item.label || entityLabel(item.value))
                    : optionLabel(field, item.value);
                return '<option value="' + esc(item.value) + '"' +
                    (String(selected) === String(item.value) ? ' selected' : '') + '>' +
                    esc(label) + '</option>';
            }).join('');
            if (field.type === 'entity' && !field.multiple && !selected) {
                // 原生 accessory 步骤在无默认实体时显示未选择；浏览器 <select>
                // 会默认选中第一项，所以显式加空占位，避免“看起来选了、实际没选”。
                opts = '<option value="">请选择实体</option>' + opts;
            }
            return '<label class="oc-select-row">' +
                '<span class="apple-option-label">' + esc(fieldLabel) + '</span>' +
                '<select class="oc-select" data-apple-change="option" data-field-name="' + esc(name) + '">' +
                    opts + '</select></label>';
        }
        if (isArray) {
            var optsHtml = (field.options || []).map(function (item) {
                var checked = selected.indexOf(item.value) >= 0;
                var label = field.type === 'entity'
                    ? (item.label || entityLabel(item.value))
                    : optionLabel(field, item.value);
                return '<label class="apple-domain">' +
                    '<input type="checkbox" data-apple-change="option" data-field-name="' + esc(name) + '"' +
                    ' value="' + esc(item.value) + '"' + (checked ? ' checked' : '') + '>' +
                    '<span>' + esc(label) + '</span>' +
                    (field.type === 'entity'
                        ? '<code class="apple-domain-type" title="HA 实体域与类型">' +
                            esc(entityDomainTypeText(item.value)) + '</code>'
                        : '<code>' + esc(item.value) + '</code>') +
                    '</label>';
            }).join('');
            if (!optsHtml) return '<div class="oc-empty">没有可选项目</div>';
            return '<div class="apple-option-label">' + esc(fieldLabel) + '</div>' +
                '<div class="apple-domain-list">' + optsHtml + '</div>';
        }
        return '<div class="apple-option-label">' + esc(fieldLabel) + '</div>' +
            '<input class="oc-select ty-key-input" type="text" data-apple-change="option"' +
            ' data-field-name="' + esc(name) + '" value="' + esc(selected == null ? '' : String(selected)) + '">';
    }

    // 提交前按字段类型收敛：number → JS number，boolean → bool，select/text → string，
    // multi_select/多选 entity → array。required 且为空的 number 直接阻止提交。
    function collectOptionValues(fields, values) {
        var source = values || {};
        var payload = {};
        var list = fields || [];
        for (var i = 0; i < list.length; i += 1) {
            var field = list[i];
            var name = field.name;
            var value = source[name];
            // HA 原生选项流程里存在「没有可选项」的步骤/字段（例如没有桥接触发
            // 设备时的 bridged_device_triggers.devices）。不能因为渲染层过滤了
            // 空选项字段就阻止整步提交：多选空值要原样提交 []，单选框无选项且
            // 可选则省略（HA 使用默认值），必填单选框无选项才报错。
            var hasOptions = Array.isArray(field.options) && field.options.length > 0;
            if ((field.type === 'select' || field.type === 'entity'
                    || field.type === 'multi_select') && !hasOptions) {
                if (field.type === 'multi_select'
                        || (field.type === 'entity' && field.multiple)) {
                    payload[name] = Array.isArray(value) ? value.slice() : [];
                    continue;
                }
                if (field.required) {
                    return { ok: false, error: '「' + optionFieldLabel(field) + '」没有可选项' };
                }
                continue;
            }
            if (field.type === 'multi_select' || (field.type === 'entity' && field.multiple)) {
                payload[name] = Array.isArray(value) ? value.slice() : [];
            } else if (field.type === 'entity') {
                payload[name] = value == null ? '' : String(value);
            } else if (field.type === 'boolean') {
                payload[name] = value === true || value === 'true';
            } else if (field.type === 'number') {
                var raw = value == null ? '' : String(value).trim();
                if (raw === '') {
                    if (field.required) {
                        return { ok: false, error: '请填写「' + optionFieldLabel(field) + '」' };
                    }
                    continue;
                }
                var numberValue = Number(raw);
                if (!isFinite(numberValue)) {
                    return { ok: false, error: '「' + optionFieldLabel(field) + '」必须是数字' };
                }
                payload[name] = numberValue;
            } else if (field.type === 'text' || field.type === 'string') {
                payload[name] = value == null ? '' : String(value);
            } else if (field.type === 'select') {
                payload[name] = value == null ? '' : String(value);
            } else {
                // 未识别的字段类型不猜测提交，避免把未来 HA 的新 selector 变成
                // 脏值；若该步骤只有未知字段，仍允许空提交并让 HA 返回真实校验错误。
                continue;
            }
        }
        return { ok: true, values: payload };
    }

    function optionStepHint(step) {
        if (step === 'init') {
            return '选择 HomeKit Bridge 的模式、包含/排除方式与同步域。默认桥模式（bridge）会暴露多个配件；accessory 模式只暴露一个实体。';
        }
        if (step === 'include') {
            return '按实体精细包含：只把下面勾选的实体暴露到 Apple 家庭。注意：如果某个域一个实体都不勾选，HA 会把该域的全部实体都包含进来；确实不想暴露某域时，请回到上一步修改同步域。';
        }
        if (step === 'exclude') {
            return '下面勾选的实体不会暴露到 Apple 家庭；其余已选域里的实体会被暴露。';
        }
        if (step === 'accessory') {
            return 'Accessory（单配件）模式只能选择一个实体；它将作为独立配件出现在 Apple 家庭。';
        }
        if (step === 'cameras') {
            return '为已包含的摄像头选择视频复制 / 音频 / 摄像头模式；不选则保持 HA/HomeKit 的默认行为。';
        }
        if (step === 'climate') {
            return '为已包含的空调/温控实体选择在 Apple 家庭里的配件类型；默认自动即可适配大多数设备。';
        }
        if (step === 'bridged_device_triggers') {
            return '高级项：这里选择的是设备自动化触发器（例如按钮/遥控器事件），不是要桥接的灯、空调或开窗器。要选择桥接哪些产品，请回到「同步域」和「包含 / 排除实体」步骤。通常这里全部不选即可；没有可用触发器的设备即使被选中，也只会生成一个只有名称、没有功能的空配件，在 Apple 家庭里会显示成类型不对。';
        }
        return '';
    }

    function renderModal() {
        var host = document.getElementById('apModalRoot');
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

        if (S.modal === 'add-bridge') {
            title = '创建 Apple Home Bridge';
            if (busy) {
                body = '<p class="oc-p">正在向 Home Assistant 申请 HomeKit Bridge 配置流程并创建桥…</p>' +
                    '<div class="oc-loading"><span class="oc-spinner"></span>正在创建 HomeKit Bridge，HomeKit 会启动并生成配对通知…</div>';
                footer = '<button class="btn btn-ghost btn-sm" data-apple-action="close-modal" disabled>取消</button>';
            } else if (!S.flowId) {
                body = errorHtml + '<p class="oc-p">未能取得 HomeKit Bridge 配置表单。请确认 HA 已加载 HomeKit 组件后重试。</p>';
                footer = '<button class="btn btn-ghost btn-sm" data-apple-action="close-modal">取消</button>' +
                    '<button class="btn btn-primary btn-sm" data-apple-action="add-bridge">重试</button>';
            } else {
                var options = (S.domainOptions || []).map(function (item) {
                    var checked = S.selectedDomains.has(item.value);
                    return '<label class="apple-domain">' +
                        '<input type="checkbox" data-apple-change="domain" value="' + esc(item.value) + '"' + (checked ? ' checked' : '') + '>' +
                        '<span>' + esc(item.label || item.value) + '</span><code>' + esc(item.value) + '</code></label>';
                }).join('');
                body = '' +
                    '<p class="oc-p">HomeKit Bridge 是 HA 内置集成。请选择要同步到 Apple 家庭的域；<b>默认只勾选 cover（开窗器）</b>，可额外勾选灯光、开关、空调等。</p>' +
                    '<div class="apple-domain-list">' + options + '</div>' +
                    '<p class="oc-hint">建议只勾选 <b>cover</b>：勾选过多域会让 Apple 家庭出现大量配件，也可能达到每桥约 150 个 accessory 的上限。' +
                        '创建后 HA 会自动分配下一个空闲端口（默认从 21064 起），本页会显示配对二维码与 PIN。</p>' +
                    errorHtml;
                footer = '<button class="btn btn-ghost btn-sm" data-apple-action="close-modal"' + (busy ? ' disabled' : '') + '>取消</button>' +
                    '<button class="btn btn-primary btn-sm" data-apple-action="confirm-create-bridge"' + (busy ? ' disabled' : '') + '>创建 HomeKit Bridge 并生成二维码</button>';
            }
        } else if (S.modal === 'pairing') {
            title = 'Apple 家庭 · 扫码配对';
            var pairingErrorHtml = S.pairingError
                ? '<div class="oc-warn">读取配对通知失败：' + esc(S.pairingError) + '</div>'
                : '';
            body = pairingBlockHtml(S.pairing, S.pairingEntry) +
                pairingErrorHtml + errorHtml +
                '<p class="oc-hint">若二维码过期或提示未找到，回到主页面点该桥的「刷新配对通知」/「重发配对通知（仅未配对桥）」。配对成功后通知会自动消失。</p>';
            footer = '<button class="btn btn-primary btn-sm" data-apple-action="close-modal">完成</button>' +
                '';
        } else if (S.modal === 'options') {
            var stepTitles = {
                init: '编辑 HomeKit Bridge：模式与同步域',
                include: '选择要包含的实体',
                exclude: '选择要排除的实体',
                accessory: '选择单配件模式实体',
                cameras: 'HomeKit 摄像头 / 音频选项',
                climate: 'HomeKit 空调配件类型',
                bridged_device_triggers: '高级：HomeKit 设备自动化触发器',
            };
            title = stepTitles[S.optionStepId] || '编辑 HomeKit Bridge 设置';
            if (busy) {
                body = '<div class="oc-loading"><span class="oc-spinner"></span>正在保存 HomeKit 设置并等待 HomeKit 重载…</div>';
                footer = '<button class="btn btn-ghost btn-sm" data-apple-action="close-modal" disabled>取消</button>';
            } else if (!S.optionFlowId) {
                body = errorHtml + '<p class="oc-p">未能打开 HomeKit 选项编辑流程，请关闭后重试。</p>';
                footer = '<button class="btn btn-ghost btn-sm" data-apple-action="close-modal">取消</button>' +
                    '<button class="btn btn-primary btn-sm" data-apple-action="edit-options" data-entry-id="' + esc(S.optionEntryId || '') + '">重试</button>';
            } else {
                var renderableFields = optionFieldsRenderable(S.optionFields);
                var hasRenderableFields = renderableFields.length > 0;
                var fieldsHtml = renderableFields.map(function (field) {
                    return '<div class="apple-option-field">' + optionFieldHtml(field) + '</div>';
                }).join('');
                var triggerNotice = '';
                if (S.optionStepId === 'bridged_device_triggers') {
                    triggerNotice = '<div class="oc-warn"><b>这里不是选择要桥接的产品！</b>灯、空调、开窗器请在「同步域」和「包含 / 排除实体」里选择。这里只用于设备自动化触发器事件（如按钮/遥控器）；通常全部不选。选了没有可用触发器的设备，只会生成只有名称、没有任何功能的空配件，在 Apple 家庭里就会显示成类型不对。</div>';
                    var removedTriggers = S.optionRemovedTriggers || [];
                    if (removedTriggers.length) {
                        triggerNotice += '<div class="oc-warn">已自动取消 ' + removedTriggers.length +
                            ' 个没有可用触发器的设备：' + esc(removedTriggers.join('、')) +
                            '。保存本步骤后这些空配件会从 Apple 家庭移除；要桥接对应的灯/空调/开窗器，请回到同步域/实体过滤选择实体。</div>';
                    }
                }
                var removedAggregates = S.optionRemovedAggregates || [];
                if (removedAggregates.length) {
                    triggerNotice += '<div class="oc-warn"><b>已自动取消 ' + removedAggregates.length +
                        ' 个 Linus Dashboard 聚合组实体：</b>' + esc(removedAggregates.join('、')) +
                        '。这些 “All Thermostats / All Lights / All Switches” 是仪表盘聚合卡，不是真实空调/灯；' +
                        '桥到 Apple 家庭会变成错误的 Thermostat 卡或重复组卡，设温会改一整组设备。' +
                        '保存后它们会从桥移除；要桥接空调/灯，请选择真实设备实体（例如真实空调而不是 All Thermostats）。</div>';
                }
                body = '<p class="oc-p">' + esc(optionStepHint(S.optionStepId)) + '</p>' +
                    triggerNotice +
                    (hasRenderableFields
                        ? fieldsHtml
                        : '<div class="oc-hint">这个步骤没有需要填写的选项（HA 原生流程里也是直接点下一步）。点「继续」即可，HA 会使用默认值或当前值进入下一步；若该步骤要求必填项，HA 会返回明确的校验错误。</div>') +
                    (S.optionStepId === 'init'
                        ? '<p class="oc-hint">默认桥模式（bridge）适合大多数场景，会按下方同步域和过滤规则暴露多个配件；accessory 模式只暴露一个配件。后续若出现摄像头/空调/桥接设备触发器选项，也会继续在本弹窗按步骤完成。端口由 HA 自动分配（当前桥端口见主页桥卡片）。</p>'
                        : '') +
                    errorHtml;
                footer = '<button class="btn btn-ghost btn-sm" data-apple-action="close-modal"' + (busy ? ' disabled' : '') + '>取消</button>' +
                    '<button class="btn btn-primary btn-sm" data-apple-action="submit-options"' + (busy ? ' disabled' : '') + '>' +
                    (hasRenderableFields
                        ? (S.optionStepId === 'init' ? '下一步：选择实体' : '保存并继续')
                        : '继续') + '</button>';
            }
        } else if (S.modal === 'rename') {
            var renameEntry = entryById(S.renameEntryId) || {};
            title = '重命名 HomeKit Bridge';
            body = '' +
                '<p class="oc-p">修改 Home Assistant 中该 HomeKit Bridge 的显示名称（实际 HomeKit 配件名以家庭 App 里显示为准）。</p>' +
                '<label class="oc-p" for="appleRenameInput"><b>新名称</b></label>' +
                '<input id="appleRenameInput" class="oc-select ty-key-input" type="text" maxlength="80"' +
                    ' data-apple-change="rename-name" value="' + esc(S.renameValue) + '">' +
                '<p class="oc-hint">端口 <b>' + esc(renameEntry.port || '') + '</b> 由 HA 自动分配，官方接口不支持在 Web 修改；重载 HomeKit 后新条目名会生效。</p>' +
                errorHtml;
            footer = '<button class="btn btn-ghost btn-sm" data-apple-action="close-modal">取消</button>' +
                '<button class="btn btn-primary btn-sm" data-apple-action="confirm-rename">保存名称</button>';
        } else if (S.modal === 'danger') {
            var dangerEntry = S.dangerEntry || {};
            var dangerName = dangerEntry.name || dangerEntry.title || dangerEntry.entry_id || '';
            var isDelete = S.dangerAction === 'delete';
            title = isDelete ? '删除 HomeKit Bridge' : '解除 Apple 家庭配对';
            body = (isDelete
                ? '<p class="oc-p">确认删除 HomeKit Bridge <b>' + esc(dangerName) + '</b>？</p>' +
                    '<ul class="oc-bullets">' +
                        '<li>会删除 HA 的 HomeKit Bridge 配置条目及其暴露的所有配件。</li>' +
                        '<li>Apple 家庭里原来添加的桥/配件会失效，需要从家庭 App 移除后重新创建并配对。</li>' +
                        '<li>此操作不可恢复；不会删除慧尖开窗器实体本身。</li>' +
                    '</ul>'
                : '<p class="oc-p">确认解除 HomeKit Bridge <b>' + esc(dangerName) + '</b> 在 Apple 家庭里的配对？</p>' +
                    '<ul class="oc-bullets">' +
                        '<li>会清除该桥的所有已配对客户端（iPhone/iPad 的「家庭」App 会失去控制）。</li>' +
                        '<li>解除后 HA 会重新生成配对二维码；旧的家庭 App 里的桥需要先移除再重新添加。</li>' +
                        '<li>不会删除 HA 配置条目与慧尖开窗器实体。</li>' +
                    '</ul>') + errorHtml;
            footer = '<button class="btn btn-ghost btn-sm" data-apple-action="close-modal"' + (busy ? ' disabled' : '') + '>取消</button>' +
                '<button class="btn btn-primary btn-sm" data-apple-action="confirm-danger"' + (busy ? ' disabled' : '') + '>' +
                (busy ? '处理中…' : (isDelete ? '确认删除桥' : '确认解除配对')) + '</button>';
        }

        host.innerHTML = '' +
            '<div class="oc-modal-mask" data-apple-action="close-modal"></div>' +
            '<div class="oc-modal-panel" role="dialog" aria-modal="true" aria-labelledby="apModalTitle">' +
                '<div class="oc-modal-head">' +
                    '<div class="oc-modal-title" id="apModalTitle">' + esc(title) + '</div>' +
                    '<button class="oc-modal-x" data-apple-action="close-modal" aria-label="关闭"' + (busy ? ' disabled' : '') + '>×</button>' +
                '</div>' +
                '<div class="oc-modal-body">' + body + '</div>' +
                '<div class="oc-modal-foot">' + footer + '</div>' +
            '</div>';
        hydratePairingQr(host);
    }

    function rerenderModalKeepScroll() {
        var host = document.getElementById('apModalRoot');
        var body = host ? host.querySelector('.oc-modal-body') : null;
        var top = body ? body.scrollTop : 0;
        renderModal();
        body = host ? host.querySelector('.oc-modal-body') : null;
        if (body) body.scrollTop = top;
    }

    function openIntegrations() {
        window.open(window.location.origin + '/config/integrations/dashboard', '_blank', 'noopener');
    }

    function closeModal() {
        if (S.modalBusy) return;
        if (S.modal === 'add-bridge' && S.flowId) {
            var flowId = S.flowId;
            S.flowId = null;
            request('integration/flow/cancel', {
                // 后端取消 flow 的 HA 请求本身 timeout=10s。
                method: 'POST', body: { flow_id: flowId }, timeout: 15000,
            }).catch(function () {});
        }
        if (S.modal === 'options' && S.optionFlowId) {
            var optionFlowId = S.optionFlowId;
            S.optionFlowId = null;
            request('options/flow/cancel', {
                method: 'POST', body: { flow_id: optionFlowId }, timeout: 15000,
            }).catch(function () {});
        }
        if (S.modal === 'pairing') {
            clearPairingState();
        }
        S.optionEntryId = null;
        S.optionStepId = '';
        S.optionFields = [];
        S.optionValues = {};
        S.optionRemovedTriggers = [];
        S.optionRemovedAggregates = [];
        S.renameEntryId = null;
        S.renameValue = '';
        S.dangerAction = null;
        S.dangerEntry = null;
        S.domainOptions = [];
        S.selectedDomains = new Set();
        S.modal = null;
        S.modalError = null;
        renderModal();
        if (S.lastFocus && typeof S.lastFocus.focus === 'function') {
            try { S.lastFocus.focus(); } catch (e) { /* ignore */ }
        }
    }

    function onRootClick(event) {
        var target = event.target.closest ? event.target.closest('[data-apple-action]') : null;
        if (!target) return;
        var action = target.getAttribute('data-apple-action');
        if (action === 'refresh') refresh();
        else if (action === 'add-bridge') openAddBridge();
        else if (action === 'edit-options') openEditOptions(target.getAttribute('data-entry-id'));
        else if (action === 'rename') openRenameBridge(target.getAttribute('data-entry-id'));
        else if (action === 'unpair') openDanger('unpair', target.getAttribute('data-entry-id'));
        else if (action === 'delete') openDanger('delete', target.getAttribute('data-entry-id'));
        else if (action === 'refresh-pairing') refreshPairing(target.getAttribute('data-entry-id'), false);
        else if (action === 'reload-pairing') refreshPairing(target.getAttribute('data-entry-id'), true);
        else if (action === 'open-integrations') openIntegrations();
    }

    function onModalClick(event) {
        var target = event.target.closest ? event.target.closest('[data-apple-action]') : null;
        if (!target) return;
        var action = target.getAttribute('data-apple-action');
        if (action === 'close-modal') closeModal();
        else if (action === 'confirm-create-bridge') confirmCreateBridge();
        else if (action === 'add-bridge') openAddBridge();
        else if (action === 'edit-options') openEditOptions(target.getAttribute('data-entry-id'));
        else if (action === 'submit-options') submitOptions();
        else if (action === 'confirm-rename') confirmRenameBridge();
        else if (action === 'confirm-danger') confirmDanger();
        else if (action === 'remove-entity') {
            var fieldName = target.getAttribute('data-field-name');
            var entityId = target.getAttribute('data-entity-id');
            var current = Array.isArray(S.optionValues[fieldName]) ? S.optionValues[fieldName] : [];
            S.optionValues[fieldName] = current.filter(function (value) { return value !== entityId; });
            rerenderModalKeepScroll();
        }
        else if (action === 'open-integrations') openIntegrations();
    }

    function onModalChange(event) {
        var target = event.target;
        if (!target || !target.getAttribute) return;
        if (target.getAttribute('data-apple-entity-add') === '1') {
            var addFieldName = target.getAttribute('data-field-name');
            var addValue = target.value || '';
            if (addValue) {
                var addList = Array.isArray(S.optionValues[addFieldName])
                    ? S.optionValues[addFieldName].slice() : [];
                if (addList.indexOf(addValue) < 0) addList.push(addValue);
                S.optionValues[addFieldName] = addList;
                rerenderModalKeepScroll();
            }
            return;
        }
        if (target.getAttribute('data-apple-change') === 'domain') {
            if (target.checked) S.selectedDomains.add(target.value);
            else S.selectedDomains.delete(target.value);
        } else if (target.getAttribute('data-apple-change') === 'option') {
            var fieldName = target.getAttribute('data-field-name');
            var field = (S.optionFields || []).filter(function (item) { return item.name === fieldName; })[0];
            if (!field) return;
            if (field.type === 'multi_select' || (field.type === 'entity' && field.multiple)) {
                var current = Array.isArray(S.optionValues[fieldName]) ? S.optionValues[fieldName].slice() : [];
                if (target.checked) {
                    if (current.indexOf(target.value) < 0) current.push(target.value);
                } else {
                    current = current.filter(function (value) { return value !== target.value; });
                }
                S.optionValues[fieldName] = current;
            } else if (field.type === 'boolean') {
                S.optionValues[fieldName] = !!target.checked;
            } else if (field.type === 'number') {
                var rawNumber = target.value;
                S.optionValues[fieldName] = rawNumber === '' ? '' : Number(rawNumber);
            } else {
                S.optionValues[fieldName] = target.value || '';
            }
        } else if (target.getAttribute('data-apple-change') === 'rename-name') {
            S.renameValue = target.value || '';
        }
    }

    function init() {
        if (S.initialized) return;
        S.initialized = true;
        var host = document.createElement('div');
        host.id = 'apModalRoot';
        host.className = 'oc-modal-root';
        host.hidden = true;
        document.body.appendChild(host);
        var root = document.getElementById('appleRoot');
        if (root) root.addEventListener('click', onRootClick);
        host.addEventListener('click', onModalClick);
        host.addEventListener('change', onModalChange);
        document.addEventListener('keydown', function (event) {
            if (event.key === 'Escape' && S.modal && !S.modalBusy) closeModal();
        });
    }

    window.AppleHome = { init: init, refresh: refresh };

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', init);
    } else {
        init();
    }
})();
