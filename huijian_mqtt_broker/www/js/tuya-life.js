/*
 * 涂鸦 / 智能生活页签 —— 慧尖开窗器 × Tuya Cloud HA Bridge
 *
 * 只调用加载项自己的 /api/tuya/ 助手（nginx 反代到容器 127.0.0.1:11000），
 * 不直接碰 HA Core，也不在浏览器里保存任何凭据。
 *
 * 本页可完成：状态检测、内置快照安装（需显式确认）、一键添加
 * Tuya Cloud HA Bridge 集成（API Key → HA config flow → 绑定二维码 →
 * 涂鸦 App 扫码 → 回本页提交绑定），以及本机开窗器清单。
 * API Key 只用于本次 HA config flow 转发，不保存在本页状态/日志。
 *
 * 依赖 huijian.js 提供的全局 INGRESS_BASE / showToast，以及 huawei-life.css
 * 的 oc-* 通用卡片/弹窗样式（脚本按 index.html 顺序加载）。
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
        modal: null,          // null | 'install' | 'setup' | 'add-integration' | 'sync'
        modalBusy: false,
        cancelling: false,
        modalError: null,
        installConfirm: false,
        syncConfirm: false,
        restartNotice: '',
        integrationFlow: null,
        integrationStep: '',  // 'api_key' | 'bind_gateway'
        integrationApiKey: '',
        integrationQr: '',
        integrationQrAvailable: false,
        integrationPlaceholders: null,
        integrationResumed: false,
        integrationReplaced: false,
        integrationReplacedExpired: false,
        justInstalled: false,
        lastFocus: null,
        initialized: false,
    };
    var _refreshPromise = null;

    // 待重启标记由助手持久化在 data_dir（status.bridge.restart_pending），
    // 不把任何凭据/状态写进浏览器存储。
    function restartNoticeText(pending) {
        if (!pending) return '';
        var version = pending.version ? (' v' + pending.version) : '';
        var action = pending.action === 'install' ? '已安装 Tuya Cloud HA Bridge' : '已同步 Tuya Cloud HA Bridge 内置补丁';
        return action + version + '，需要完整重启 Home Assistant 才能加载新代码。';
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
            console.log('[tuya-life]', message);
        }
    }

    function apiBase() {
        try {
            return INGRESS_BASE + 'api/tuya/';
        } catch (e) {
            return window.location.pathname.replace(/\/[^/]*$/, '/') + 'api/tuya/';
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
            var text = await response.text();
            var data = null;
            if (text) {
                try { data = JSON.parse(text); } catch (e) { data = null; }
            }
            if (!response.ok) {
                var message = (data && (data.error || data.message)) || ('请求失败（HTTP ' + response.status + '）');
                var error = new Error(message);
                error.status = response.status;
                error.code = data && data.code;
                throw error;
            }
            // 2xx 也不等于成功：反代/SSO/维护页常返回 200 HTML。以前 JSON
            // 解析失败被吞掉，data || {ok:true} 会把整页的写操作也伪装成
            // 成功。所有本地助手接口成功时都必须返回带 ok:true 的 JSON 对象。
            if (!data || typeof data !== 'object' || Array.isArray(data) || data.ok !== true) {
                throw new Error('助手返回异常（HTTP ' + response.status +
                    '）：响应不是预期的 JSON 成功数据，可能被登录页/反向代理拦截，请稍后重试');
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
        render();
        try {
            var status = await request('status', { timeout: 60000 });
            // request 已保证是 ok:true 的 JSON；这里再校验本页依赖的字段，
            // 避免缺少 ha_version_ok 时被误显示成“HA 版本不支持”。
            if (!status || typeof status.ha_version_ok !== 'boolean' ||
                !status.bridge || typeof status.bridge !== 'object') {
                throw new Error('助手返回的状态数据缺少必要字段（HA 版本或桥接状态），请检查反向代理/登录页后重试');
            }
            S.status = status;
            var bridge = status.bridge || {};
            var entries = bridge.entries || [];
            // HA 已加载 config flow handler，说明重启完成；清理安装瞬时标记。
            if (bridge.config_flow_ready === true) S.justInstalled = false;
            S.restartNotice = restartNoticeText(bridge.restart_pending);
            if (status.ha_version_ok && bridge.installed && entries.length) {
                try {
                    var openers = await request('openers', { timeout: 60000 });
                    if (!openers || !Array.isArray(openers.items)) {
                        throw new Error('助手返回的开窗器数据格式异常（缺少 items 列表），请稍后重试');
                    }
                    S.openers = openers;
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

    // 与华为页同一套并发刷新语义：refresh() 共享在飞 Promise；写操作后用
    // refreshAfterWrite() 等旧快照结束再强制刷新，避免旧响应覆盖写后状态。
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

    async function confirmInstall() {
        if (!S.installConfirm || S.modalBusy) return;
        S.modalBusy = true;
        S.modalError = null;
        renderModal();
        try {
               var result = await request('install', { method: 'POST', body: { confirm: true }, timeout: 60000 });
               S.installConfirm = false;
               S.justInstalled = true;
               S.modal = null;
            S.modalBusy = false;
            toast('已安装 Tuya Cloud HA Bridge v' + (result.version || '') + '，请重启 Home Assistant', 'ok');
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

       async function confirmSyncTuya() {
           if (!S.syncConfirm || S.modalBusy) return;
           S.modalBusy = true;
           S.modalError = null;
           renderModal();
           try {
               var result = await request('bridge/sync', { method: 'POST', body: { confirm: true }, timeout: 60000 });
               S.syncConfirm = false;
               if (result.changed === false) {
                   toast('Tuya Cloud HA Bridge 已是内置快照版本，无需同步', 'ok');
               } else {
                   toast('已同步内置 Tuya Bridge 补丁，请重启 Home Assistant', 'ok');
               }
               S.modal = null;
               S.modalBusy = false;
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

       async function ackRestartNotice() {
           if (S.busy) return;
           S.busy = true;
           render();
           try {
               await request('bridge/restart-ack', { method: 'POST', body: {}, timeout: 10000 });
               await refreshAfterWrite();
               toast('已清除重启提示；请确认 HA 已完整重启并加载新版本', 'ok');
           } catch (e) {
               toast(e.message || String(e), 'err');
           } finally {
               S.busy = false;
               render();
           }
       }

       function clearIntegrationState() {
           S.integrationFlow = '';
           S.integrationStep = '';
           S.integrationApiKey = '';
           S.integrationQr = '';
           S.integrationQrAvailable = false;
           S.integrationPlaceholders = null;
           S.integrationResumed = false;
           S.integrationReplaced = false;
           S.integrationReplacedExpired = false;
       }

       function handleFlowExpired(e) {
           clearIntegrationState();
           S.modalError = (e && e.message ? e.message : '涂鸦配置流程已失效') +
               '（旧二维码与流程 ID 已清除，请点「重试」重新开始）';
       }

       async function openAddIntegration() {
        if (S.busy || S.modalBusy) return;
        if (!S.status || !S.status.bridge || !S.status.bridge.installed) {
            toast('请先安装 Tuya Cloud HA Bridge', 'warn');
            return;
        }
        if ((S.status.bridge.entries || []).length) {
            toast('虚拟网关已创建，无需重复添加；请到涂鸦 App 的网关面板添加子设备', 'warn');
            return;
        }
        S.lastFocus = document.activeElement;
        S.busy = true;
        S.modal = 'add-integration';
        S.modalBusy = true;
        S.cancelling = false;
        S.modalError = null;
        clearIntegrationState();
        render();
        renderModal();
        try {
            // 后端 start 最坏 ~80s（版本 10s + handlers 15s + 旧 flow GET 15s
            // + 清理 DELETE 10s + POST 30s），这里留 20s 余量；仍小于 nginx
            // proxy_read_timeout 150s。
            var result = await request('integration/flow/start', { method: 'POST', body: {}, timeout: 100000 });
            S.integrationFlow = result.flow_id || '';
            S.integrationStep = result.step === 'bind_gateway' ? 'bind_gateway' : 'api_key';
            S.integrationPlaceholders = result.placeholders || null;
            S.integrationResumed = !!result.resumed;
            S.integrationReplaced = !!result.replaced;
            S.integrationReplacedExpired = !!result.replaced_expired;
            S.integrationQr = result.qr_code || '';
            S.integrationQrAvailable = !!result.qr_available;
        } catch (e) {
            S.modalError = e.message || String(e);
        } finally {
            S.busy = false;
            S.modalBusy = false;
            render();
            renderModal();
        }
    }

    async function submitTuyaApiKey() {
        if (S.modalBusy || !S.integrationFlow) return;
        var apiKey = String(S.integrationApiKey || '').trim();
        if (!apiKey) {
            S.modalError = '请输入 tuya.ai 的 API Key';
            renderModal();
            return;
        }
        S.modalBusy = true;
        S.modalError = null;
        renderModal();
        try {
            var result = await request('integration/flow/submit-api-key', {
                method: 'POST',
                body: { flow_id: S.integrationFlow, api_key: apiKey },
                timeout: 130000,
            });
            S.integrationApiKey = '';  // 不在页面状态里保留密钥
            S.integrationStep = result.step === 'bind_gateway' ? 'bind_gateway' : (result.step || 'bind_gateway');
            S.integrationQr = result.qr_code || '';
            S.integrationQrAvailable = !!result.qr_available;
            S.integrationPlaceholders = result.placeholders || S.integrationPlaceholders;
        } catch (e) {
            if (e && e.code === 'flow_expired') {
                handleFlowExpired(e);
            } else {
                S.modalError = e.message || String(e);
            }
        } finally {
            S.modalBusy = false;
            renderModal();
        }
    }

    async function confirmTuyaBind() {
        if (S.modalBusy || !S.integrationFlow) return;
        S.modalBusy = true;
        S.modalError = null;
        renderModal();
        try {
            var result = await request('integration/flow/confirm-bind', {
                method: 'POST',
                body: { flow_id: S.integrationFlow },
                timeout: 135000,
            });
            clearIntegrationState();
            S.modal = null;
            S.modalBusy = false;
            toast('Tuya Cloud HA Bridge 已创建（' + (result.title || '') + '），正在刷新…', 'ok');
            await refreshAfterWrite();
        } catch (e) {
            S.modalBusy = false;
            if (e && e.code === 'flow_expired') {
                handleFlowExpired(e);
            } else {
                S.modalError = e.message || String(e);
            }
        } finally {
            S.modalBusy = false;
            renderModal();
            render();
        }
    }

    async function confirmAddIntegration() {
        if (S.integrationStep === 'bind_gateway') return confirmTuyaBind();
        return submitTuyaApiKey();
    }

    // ------------------------------------------------------------------ 渲染

    function heroHtml() {
        var s = S.status;
        var pillClass = 'oc-pill-neutral';
        var pillText = '检测中';
        if (s) {
            var bridge = s.bridge || {};
            var entries = bridge.entries || [];
            if (!s.ha_version_ok) { pillClass = 'oc-pill-warn'; pillText = 'HA 版本不支持'; }
            else if (!bridge.installed) { pillClass = 'oc-pill-neutral'; pillText = '未安装'; }
            else if (!entries.length) { pillClass = 'oc-pill-warn'; pillText = '待创建虚拟网关'; }
            else { pillClass = 'oc-pill-ok'; pillText = '已创建 ' + entries.length + ' 个虚拟网关'; }
        }
        return '' +
            '<div class="card oc-hero">' +
                '<div class="oc-hero-main">' +
                    '<div class="oc-eyebrow">TUYA SMART · TUYA CLOUD HA BRIDGE</div>' +
                    '<h2 class="oc-title">涂鸦 / 智能生活</h2>' +
                    '<p class="oc-sub">把慧尖开窗器同步为涂鸦智能里的虚拟子设备：开 / 关 / 停 与位置滑块双向同步。</p>' +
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
                    '涂鸦官方桥接组件要求 <b>' + esc(s.min_ha_version || '2026.3.0') + '</b> 或更高。</p>' +
                '<p class="oc-p">请先升级 Home Assistant Core，再回到本页。这里不会显示操作入口，也不会写入任何配置。</p>' +
            '</div>';
    }

    function heroBannerHtml() {
        if (!S.error) return '';
        return '<div class="card oc-card oc-error">' +
            '<div class="oc-error-title">与助手通信失败</div>' +
            '<div class="oc-p">' + esc(S.error) + '</div>' +
            '<button class="btn btn-ghost btn-sm" data-ty-action="refresh">重试</button>' +
            '</div>';
    }

    function statusCardHtml() {
        var s = S.status;
        var b = s.bridge || {};
        var entries = b.entries || [];
        var installed = b.installed;
        var enabled = entries.filter(function (entry) { return !entry.disabled; }).length;
        return '' +
            '<div class="card oc-card oc-status-card">' +
                '<div class="oc-card-head">' +
                    '<div class="oc-card-title">连接状态</div>' +
                    '<button class="btn btn-ghost btn-sm" data-ty-action="refresh"' + (S.busy || S.loading ? ' disabled' : '') + '>刷新</button>' +
                '</div>' +
                '<div class="oc-kv">' +
                    '<div class="oc-kv-row"><span class="oc-k">Home Assistant</span>' +
                        '<span class="oc-v">' + esc(s.ha_version || '未知') +
                        '<span class="oc-ok">✓ 满足 ≥ ' + esc(s.min_ha_version || '2026.3.0') + '</span></span></div>' +
                    '<div class="oc-kv-row"><span class="oc-k">Tuya Cloud HA Bridge</span>' +
                        '<span class="oc-v">' + (installed
                            ? '已安装 <code>v' + esc(b.version || '?') + '</code>'
                            : '<span class="oc-warn-inline">未安装</span>') + '</span></div>' +
                    '<div class="oc-kv-row"><span class="oc-k">虚拟网关</span>' +
                        '<span class="oc-v">' + (entries.length
                            ? entries.length + ' 个已配置（' + enabled + ' 个启用）'
                            : (installed ? '尚未创建' : '—')) + '</span></div>' +
                '</div>' +
                (s.ha_api_error ? '<div class="oc-warn">读取 HA Core 状态失败：' + esc(s.ha_api_error) + '</div>' : '') +
                (s.registry_error ? '<div class="oc-warn">读取 HA 实体注册表失败：' + esc(s.registry_error) + '</div>' : '') +
                (installed && b.update_available
                    ? '<div class="oc-warn">本页内置快照 <b>v' + esc(b.vendor_version) + '</b> 与已安装 <b>v' + esc(b.version) +
                        '</b> 不同（同版本也可能是补丁差异）。可点「同步内置补丁…」在 Web 内更新，保留涂鸦凭据/网关绑定；同步后需重启 HA。' +
                        '<div class="oc-btnrow"><button class="btn btn-primary btn-sm" data-ty-action="open-sync"' + ((S.busy || S.loading) ? ' disabled' : '') +
                        '>同步内置补丁…</button></div>' +
                        '<p class="oc-hint">注意：点这个按钮只会打开确认框；还需在弹窗里点「确认同步」才会真正写入并备份。成功后必须完整重启 Home Assistant。</p></div>'
                    : '') +
                (S.restartNotice
                    ? '<div class="oc-warn"><b>等待重启 Home Assistant</b>：' + esc(S.restartNotice) +
                        '<div class="oc-btnrow"><button class="btn btn-ghost btn-sm" data-ty-action="clear-restart"' + (S.busy ? ' disabled' : '') + '>我已重启 HA，清除提示</button></div></div>'
                    : '') +
                '</div>';
    }

    function installCardHtml() {
        var b = S.status.bridge || {};
        var vendor = !!b.vendor_available;
        var vendorVersion = b.vendor_version || '1.1.2';
        return '' +
            '<div class="card oc-card">' +
                '<div class="oc-card-title">第一步 · 安装 Tuya Cloud HA Bridge</div>' +
                '<p class="oc-p">没有检测到 <code>custom_components/tuya_cloud_ha_bridge</code>。' +
                    '这是涂鸦官方账号发布的 Home Assistant 自定义集成，负责与涂鸦云通信，必须安装后才能使用本页。</p>' +
                '<p class="oc-p">推荐使用加载项内置的上游源码快照（MIT，<b>v' + esc(vendorVersion) + '</b>）' +
                    '一键复制到 HA 配置目录；也可以自行用 HACS 按自定义仓库安装。</p>' +
                '<div class="oc-btnrow">' +
                    (vendor
                        ? '<button class="btn btn-primary btn-sm" data-ty-action="install"' + (S.busy ? ' disabled' : '') + '>从内置快照安装…</button>'
                        : '<span class="oc-warn-inline">本次镜像未内置涂鸦桥接快照，请用 HACS 安装。</span>') +
                    '<a class="btn btn-ghost btn-sm" href="https://github.com/tuya/tuya_cloud_ha_bridge" target="_blank" rel="noopener noreferrer">查看 GitHub 仓库</a>' +
                '</div>' +
                '<p class="oc-hint">安装后需要 <b>重启 Home Assistant</b>；重启后刷新本页，会出现「一键添加 Tuya Cloud HA Bridge 集成…」按钮，可在本页完成 API Key 提交和二维码扫码绑定。</p>' +
            '</div>';
    }

    function setupStepsHtml(compact) {
        var steps = '' +
            '<ol class="oc-steps">' +
                '<li><b>先取 API Key</b>：登录 <a href="https://tuya.ai/" target="_blank" rel="noopener noreferrer">tuya.ai</a>，' +
                    '按提示用涂鸦 App 扫码登录，进入 <b>API Key 管理</b> 创建并复制 API Key。' +
                    '（上游 README 的入口说明不准确；官方 issue #4 里用户实测的入口是 tuya.ai 控制台。）' +
                    'API Key 与账号区域有关，中国大陆账号对应区域前缀 <code>sk-AY</code>。</li>' +
                '<li><b>在本页一键添加集成</b>：点「一键添加 Tuya Cloud HA Bridge 集成…」→ 粘贴 API Key → 提交；' +
                    '本页会调用 HA 配置流程并展示绑定二维码（不需要先去 HA 集成页搜索）。</li>' +
                '<li><b>涂鸦 App 扫码并回本页提交</b>：用涂鸦智能 / 智能生活 App（<b>≥ 7.6.0</b>）扫一扫，添加虚拟网关；' +
                    '扫完<b>必须回到本页点「我已扫码，提交绑定」</b>；没提交就直接关页，App 里的网关会不可用。</li>' +
                '<li><b>在 App 里添加子设备</b>：打开涂鸦 App 的虚拟网关面板 → 添加子设备 → 勾选要同步的 HA 设备（如本页下方的开窗器）。</li>' +
            '</ol>';
        if (compact) return '<details class="oc-details"><summary>创建虚拟网关的步骤（首次使用）</summary>' + steps + '</details>';
        return steps;
    }

    function setupCardHtml() {
        var b = S.status.bridge || {};
        var ready = b.config_flow_ready !== false;
        var notReady = !ready
            ? '<div class="oc-warn"><b>Home Assistant 还没有加载 Tuya Cloud HA Bridge。</b> ' +
                esc(b.config_flow_error || '刚安装/同步后必须先完整重启 Home Assistant，再回来刷新本页。') +
                '<div class="oc-btnrow"><button class="btn btn-primary btn-sm" data-ty-action="refresh"' + (S.loading ? ' disabled' : '') + '>重启后我已刷新</button></div></div>'
            : '';
        return '' +
            '<div class="card oc-card">' +
                '<div class="oc-card-title">第二步 · 一键创建涂鸦虚拟网关</div>' +
                '<p class="oc-p">Tuya Cloud HA Bridge 已安装' +
                    (S.justInstalled || !ready ? '，但需要先<b>重启 Home Assistant</b> 让它加载' : '') +
                    '，还没有虚拟网关条目。' + (ready
                        ? '点下方按钮在本页完成集成添加、API Key 提交和二维码绑定；完成后会自动刷新。'
                        : '重启 Home Assistant 前，「一键添加集成」会返回 Invalid handler specified；请先完成重启并刷新本页。') + '</p>' +
                notReady +
                activeFlowHintHtml() +
                setupStepsHtml(false) +
                '<div class="oc-btnrow">' +
                    (ready ? '<button class="btn btn-primary btn-sm" data-ty-action="add-integration"' + ((S.busy || S.loading) ? ' disabled' : '') + '>一键添加 Tuya Cloud HA Bridge 集成…</button>' : '') +
                    '<button class="btn btn-ghost btn-sm" data-ty-action="refresh"' + (S.loading ? ' disabled' : '') + '>我已创建，刷新</button>' +
                '</div>' +
                '<p class="oc-hint">安装与添加集成后，如果仍提示未创建：确认 HA 已重启，且该集成没有被禁用。</p>' +
            '</div>';
    }

    function gatewayCardHtml() {
        var entries = (S.status.bridge && S.status.bridge.entries) || [];
        var chips = entries.map(function (entry) {
            var label = entry.gateway_name || entry.title || 'Tuya Cloud HA Bridge';
            return '<span class="oc-chip is-managed" title="' + esc(entry.entry_id) + '">' +
                esc(label) + (entry.disabled ? ' <small>已停用</small>' : '') + '</span>';
        }).join('');
        return '' +
            '<div class="card oc-card">' +
                '<div class="oc-card-head">' +
                    '<div class="oc-card-title">虚拟网关<span class="oc-tag">' + entries.length + ' 个</span></div>' +
                '</div>' +
                '<p class="oc-p">已在 HA 配置条目里找到这些 Tuya Cloud HA Bridge 网关。' +
                    '网关的在线状态与已添加的子设备列表由涂鸦云/App 管理，本页只能读到 HA 侧的条目。</p>' +
                '<div class="oc-chips">' + chips + '</div>' +
                '<details class="oc-details" style="margin-top:8px"><summary>高级 / 故障排查（HA 集成页面备用）</summary>' +
                    '<p class="oc-hint">安装/同步 Bridge、添加集成、API Key 提交、二维码绑定、回本页提交绑定，全部可在本页完成。' +
                        '只有需要查看 HA 原始集成条目、或涂鸦上游要求进 HA 排查时，才需要打开 HA 集成页面。</p>' +
                    '<button class="btn btn-ghost btn-sm" data-ty-action="open-integrations">打开 HA 集成页面（备用）</button>' +
                '</details>' +
            '</div>';
    }

    function openersCardHtml() {
        var openers = S.openers;
        if (!openers) {
            return '' +
                '<div class="card oc-card">' +
                    '<div class="oc-card-title">本机慧尖开窗器</div>' +
                    (S.openersError
                        ? '<div class="oc-warn">读取开窗器失败：' + esc(S.openersError) + '</div>' +
                          '<button class="btn btn-ghost btn-sm" data-ty-action="refresh">重试</button>'
                        : '<div class="oc-loading"><span class="oc-spinner"></span>正在读取本机开窗器…</div>') +
                '</div>';
        }
        var items = openers.items || [];
        var list = items.map(function (item) {
            var position = (item.position === null || item.position === undefined)
                ? '—' : (item.position + '%');
            var stateText = item.state === 'open' ? '打开' : (item.state === 'closed' ? '关闭' : item.state);
            return '' +
                '<div class="oc-device tuya-static">' +
                    '<span class="oc-device-body">' +
                        '<span class="oc-device-top">' +
                            '<span class="oc-device-name">' + esc(item.name) + '</span>' +
                            '<span class="oc-device-actions"><span class="oc-badge">可到 App 勾选</span></span>' +
                        '</span>' +
                        '<span class="oc-device-meta"><code>' + esc(item.entity_id) + '</code></span>' +
                        '<span class="oc-device-meta">SN ' + esc(item.device_sn) + ' · ' + esc(stateText) +
                            ' · 位置 ' + esc(position) +
                            (item.can_position ? '' : ' · 不支持百分比') +
                            (item.tilt_capable ? ' · 支持内倒（不会同步到涂鸦）' : ' · 无内倒控制') + '</span>' +
                    '</span>' +
                '</div>';
        }).join('');
        return '' +
            '<div class="card oc-card">' +
                '<div class="oc-card-head">' +
                    '<div class="oc-card-title">本机慧尖开窗器<span class="oc-tag">' + items.length + ' 台</span></div>' +
                    '<span class="oc-muted">请在涂鸦 App 的网关面板里勾选</span>' +
                '</div>' +
                '<p class="oc-p">以下开窗器来自慧尖集成（只认 <code>unique_id</code> 以 <code>_cover</code> 结尾的 cover，不看名字）。' +
                    '涂鸦云的子设备列表由官方桥接组件在 App 里展示，请到 <b>涂鸦 App → 虚拟网关 → 添加子设备</b> 里勾选；本页只读，不能替你添加或删除。</p>' +
                (openers.ha_api_ok === false ? '<div class="oc-warn">HA Core 状态读取失败，名称/位置可能不准确：' + esc(openers.ha_api_error || '') + '</div>' : '') +
                (items.length
                    ? '<div class="oc-device-list">' + list + '</div>'
                    : '<div class="oc-empty">没有发现慧尖开窗器。请确认慧尖集成已加载、至少有一台开窗器已接入本机 HA。</div>') +
                '<p class="oc-hint">涂鸦官方桥还支持灯、开关、风扇、空调、加湿器、扫地机、热水器等 HA 实体；' +
                    '它们同样在涂鸦 App 的添加子设备列表里出现，本页不重复判断可绑定性。</p>' +
            '</div>';
    }

    function limitsCardHtml() {
        return '' +
            '<div class="card oc-card">' +
                '<div class="oc-card-title">当前映射的能力边界<span class="oc-tag">使用前先看</span></div>' +
                '<ul class="oc-bullets">' +
                    '<li>上游窗帘转换器只映射 <b>开 / 关 / 停 / 位置</b>；<b>内倒、速度、力度、电量不会同步</b>到涂鸦。</li>' +
                    '<li>涂鸦手机 App 可双向控制；<b>涂鸦中控屏/面板</b>下发的控制可能不回传 HA（上游 issue #9）。</li>' +
                    '<li>App 里看不到子设备时：确认安装的是上游最新源码，不要用旧 Release（上游 issue #2/#3）。</li>' +
                    '<li>状态与命令都经过<b>涂鸦云</b>（Tuya Link MQTT）；HA 需能访问涂鸦 MQTT，断网不可控。</li>' +
                    '<li>环境要求：HA <b>≥ ' + esc((S.status && S.status.min_ha_version) || '2026.3.0') + '</b>；涂鸦 App <b>≥ 7.6.0</b>。</li>' +
                '</ul>' +
                '<p class="oc-hint">以上按上游仓库 2026-12-23 的代码与 issue 整理；上游仍在早期迭代，以实测为准。</p>' +
            '</div>';
    }

    function render() {
        var root = document.getElementById('tuyaRoot');
        if (!root) return;
        var html = heroHtml();
        if (!S.status) {
            if (S.error) {
                html += heroBannerHtml();
            } else {
                html += '<div class="card oc-card"><div class="oc-loading"><span class="oc-spinner"></span>正在检测涂鸦助手与 HA 状态…</div></div>';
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
        var bridge = s.bridge || {};
        if (!bridge.installed) {
            html += installCardHtml();
            root.innerHTML = html;
            return;
        }
        var entries = bridge.entries || [];
        if (!entries.length) {
            html += setupCardHtml();
            root.innerHTML = html;
            return;
        }
        html += gatewayCardHtml();
        html += openersCardHtml();
        html += limitsCardHtml();
        html += '<div class="oc-howto-link"><button class="btn btn-ghost btn-sm" data-ty-action="open-setup">首次使用？查看创建向导</button></div>';
        root.innerHTML = html;
    }

    // 助手侧会把活动 flow 记在 data_dir（页面刷新/关闭/多标签页后仍可定位）。
    // 这里只读取 status 里的时间/步骤元数据做提示；不自动取消 flow——用户可能
    // 正在切到涂鸦 App 扫码，pagehide/unload 取消会误伤正常绑定。
    function activeFlowHintHtml() {
        var flow = S.status && S.status.active_flow;
        if (!flow) return '';
        if (flow.expired) {
            return '<p class="oc-hint">检测到上一次未完成的配置流程记录（已超过有效期）。再次点「一键添加」会先清理旧流程与临时连接，再重新创建。</p>';
        }
        var stepText = flow.step === 'bind_gateway' ? '扫码绑定' :
            (flow.step === 'api_key' ? 'API Key 提交' : '进行中');
        return '<p class="oc-hint">检测到上一次未完成的配置流程（' + esc(stepText) +
            '步骤）。刷新或关闭页面后再次点「一键添加」会自动恢复，不会创建重复流程。</p>';
    }

    function integrationRecoveryHtml() {
        if (S.integrationResumed) {
            return '<div class="oc-hint" data-ty-flow="resumed">已恢复上一次未完成的配置流程，' +
                (S.integrationStep === 'bind_gateway'
                    ? '可直接使用下方二维码或继续提交绑定。'
                    : '请输入 API Key 继续。') + '</div>';
        }
        if (S.integrationReplacedExpired) {
            return '<div class="oc-hint" data-ty-flow="expired">上一次配置流程已超过有效期，已清理旧流程与临时连接并重新创建；请使用下方新的二维码或重新提交 API Key。</div>';
        }
        if (S.integrationReplaced) {
            return '<div class="oc-hint" data-ty-flow="replaced">上一次配置流程已失效，已清理并重新创建；请使用下方新的二维码或重新提交 API Key。</div>';
        }
        return '';
    }

    // ------------------------------------------------------------------ 弹窗

    function renderModal() {
        var host = document.getElementById('tyModalRoot');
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
        var recoveryHtml = integrationRecoveryHtml();

        if (S.modal === 'add-integration') {
            var ph = S.integrationPlaceholders || {};
            title = S.integrationStep === 'bind_gateway' ? '涂鸦虚拟网关 · 扫码绑定' : '一键添加 Tuya Cloud HA Bridge 集成';
            if (S.modalBusy) {
                body = '<p class="oc-p">' +
                    (S.cancelling
                        ? '正在取消配置流程并等待 HA 释放临时连接，请稍候…'
                        : (S.integrationStep === 'bind_gateway'
                            ? '正在提交绑定并等待 HA 创建 Tuya Cloud HA Bridge 条目…'
                            : '正在与 HA 和涂鸦云端通信，请稍候…')) +
                    '</p><div class="oc-loading"><span class="oc-spinner"></span>请稍候…</div>' + errorHtml;
                footer = '<button class="btn btn-ghost btn-sm" data-ty-action="close-modal" disabled>取消</button>';
            } else if (!S.integrationFlow) {
                body = errorHtml + '<p class="oc-p">未能取得 Tuya Cloud HA Bridge 配置表单。请确认集成已安装且已重启 HA 加载，然后重试。</p>';
                footer = '<button class="btn btn-ghost btn-sm" data-ty-action="close-modal">取消</button>' +
                    '<button class="btn btn-primary btn-sm" data-ty-action="add-integration">重试</button>';
            } else if (S.integrationStep === 'bind_gateway') {
                var qrHtml = '';
                if (S.integrationQrAvailable) {
                    qrHtml = '<div class="ty-qr-center"><div id="tyQrBox" class="ty-qr-box" aria-label="涂鸦绑定二维码"></div>' +
                        '<div class="oc-hint">用涂鸦智能 / 智能生活 App（≥ 7.6.0）扫一扫，添加虚拟网关</div></div>';
                } else {
                    qrHtml = '<div class="oc-warn">HA 没有通过接口返回二维码数据。请点下方「打开 HA 集成页面」在 HA 向导里扫码，再回本页点「我已扫码，提交绑定」。</div>';
                }
                body = '' +
                    recoveryHtml +
                    '<p class="oc-p">涂鸦云端已创建临时虚拟网关' + (ph.device_name ? '（<b>' + esc(ph.device_name) + '</b>）' : '') + '。请按下面步骤完成绑定：</p>' +
                    qrHtml +
                    '<ol class="oc-steps">' +
                        '<li>打开涂鸦智能 / 智能生活 App（≥ 7.6.0）→ 扫一扫上面的二维码（或 HA 集成向导里的二维码）添加虚拟网关。</li>' +
                        '<li>扫码并在 App 里确认添加后，<b>回到本页</b>点「我已扫码，提交绑定」。</li>' +
                        '<li>条目创建成功后本页会自动刷新；再在涂鸦 App 的虚拟网关面板里添加子设备，勾选本页的开窗器。</li>' +
                    '</ol>' +
                    '<div class="oc-btnrow"><button class="btn btn-ghost btn-sm" data-ty-action="open-integrations">打开 HA 集成页面（备用）</button></div>' +
                    errorHtml;
                footer = '<button class="btn btn-ghost btn-sm" data-ty-action="close-modal">取消</button>' +
                    '<button class="btn btn-primary btn-sm" data-ty-action="confirm-add-integration">我已扫码，提交绑定</button>';
            } else {
                body = '' +
                    recoveryHtml +
                    '<p class="oc-p">将调用 HA 的 <code>Tuya Cloud HA Bridge</code> 配置流程：先提交 API Key 创建临时虚拟网关，下一步在本页展示绑定二维码。</p>' +
                    '<label class="oc-p" for="tyApiKeyInput"><b>涂鸦 API Key</b></label>' +
                    '<input id="tyApiKeyInput" class="oc-select ty-key-input" type="password" autocomplete="off" spellcheck="false"' +
                        ' data-ty-change="integration-api-key" value="' + esc(S.integrationApiKey) + '" placeholder="粘贴 tuya.ai 的 API Key">' +
                    '<p class="oc-hint">在 <a href="https://tuya.ai/" target="_blank" rel="noopener noreferrer">tuya.ai</a> 用涂鸦 App 扫码登录 → API Key 管理 创建并复制。' +
                        '中国大陆账号通常以 <code>sk-AY</code> 开头。API Key 只用于本次 HA 配置流程转发，本页不保存、不写日志；提交成功后输入框会清空。</p>' +
                    errorHtml;
                footer = '<button class="btn btn-ghost btn-sm" data-ty-action="close-modal">取消</button>' +
                    '<button class="btn btn-primary btn-sm" data-ty-action="confirm-add-integration">提交 API Key 并获取二维码</button>';
            }
        } else if (S.modal === 'sync') {
            var syncBridge = S.status.bridge || {};
            title = '同步内置 Tuya Bridge 补丁';
            body = '' +
                '<p class="oc-p">将把加载项内置的 Tuya Cloud HA Bridge 快照（<b>v' + esc(syncBridge.vendor_version || '?') + '</b>）' +
                    '同步到已安装副本（<code>/config/custom_components/tuya_cloud_ha_bridge/</code>，当前 v' + esc(syncBridge.version || '?') + '）。</p>' +
                '<ul class="oc-bullets">' +
                    '<li>会替换 <b>custom_components/tuya_cloud_ha_bridge</b> 的代码为加载项内置快照（含同版本补丁差异）。</li>' +
                    '<li><b>不会动</b>涂鸦 API Key、虚拟网关绑定、已添加子设备与 .storage 数据。</li>' +
                    '<li>覆盖前会备份已安装代码到加载项数据目录；旧代码仍在运行，<b>完成后必须重启 Home Assistant</b>。</li>' +
                '</ul>' +
                '<label class="oc-check-row"><input type="checkbox" data-ty-change="sync-confirm"' + (S.syncConfirm ? ' checked' : '') + '>' +
                    '<span>我已确认要把内置 Tuya Bridge 快照同步到 HA 配置目录，并会重启 Home Assistant</span></label>' +
                errorHtml +
                (busy ? '<div class="oc-loading"><span class="oc-spinner"></span>正在备份并同步 Tuya Cloud HA Bridge…</div>' : '');
            footer = '' +
                '<button class="btn btn-ghost btn-sm" data-ty-action="close-modal"' + (busy ? ' disabled' : '') + '>取消</button>' +
                '<button class="btn btn-primary btn-sm" data-ty-action="confirm-sync"' + ((busy || !S.syncConfirm) ? ' disabled' : '') + '>' +
                    (busy ? '同步中…' : '确认同步') + '</button>';
        } else if (S.modal === 'install') {
            title = '安装 Tuya Cloud HA Bridge（内置快照）';
            body = '' +
                '<p class="oc-p">将从加载项内置的源码快照（MIT，<b>v' + esc((S.status.bridge || {}).vendor_version || '') + '</b>）' +
                    '复制到 <code>/config/custom_components/tuya_cloud_ha_bridge/</code>。</p>' +
                '<ul class="oc-bullets">' +
                    '<li>这是涂鸦官方账号发布的 Home Assistant 自定义集成，使用涂鸦云做双向同步。</li>' +
                    '<li>若目标目录已是有效安装，<b>不会覆盖</b>；若目录存在但 manifest 缺失/损坏，会先备份损坏目录再重装修复。</li>' +
                    '<li>复制完成后必须<b>重启 Home Assistant</b> 才会加载；之后还要在 HA 里添加集成并扫码绑定。</li>' +
                '</ul>' +
                '<label class="oc-check-row"><input type="checkbox" data-ty-change="install-confirm"' + (S.installConfirm ? ' checked' : '') + '>' +
                    '<span>我已确认要安装到 HA 配置目录，并知道需要重启 Home Assistant</span></label>' +
                errorHtml +
                (busy ? '<div class="oc-loading"><span class="oc-spinner"></span>正在复制 Tuya Cloud HA Bridge…</div>' : '');
            footer = '' +
                '<button class="btn btn-ghost btn-sm" data-ty-action="close-modal"' + (busy ? ' disabled' : '') + '>取消</button>' +
                '<button class="btn btn-primary btn-sm" data-ty-action="confirm-install"' + ((busy || !S.installConfirm) ? ' disabled' : '') + '>' +
                    (busy ? '安装中…' : '确认安装') + '</button>';
        } else if (S.modal === 'setup') {
            title = '涂鸦虚拟网关创建向导';
            body = '' +
                '<p class="oc-p">第一次把 HA 设备接入涂鸦 / 智能生活，按下面顺序在 HA 与涂鸦 App 里操作。已经创建好网关的话，直接到 App 的网关面板添加子设备即可。</p>' +
                setupStepsHtml(false) +
                '<p class="oc-hint">API Key 只用于本次 HA 配置流程转发，本页不保存、不写日志；后续绑定/连接由 HA 的 Tuya Cloud HA Bridge 集成处理。</p>';
            footer = '' +
                '<button class="btn btn-ghost btn-sm" data-ty-action="close-modal">完成</button>' +
                (((S.status && S.status.bridge && S.status.bridge.entries) || []).length
                    ? ''
                    : '<button class="btn btn-primary btn-sm" data-ty-action="add-integration">一键添加 Tuya Cloud HA Bridge 集成…</button>');
        }

        host.innerHTML = '' +
            '<div class="oc-modal-mask" data-ty-action="close-modal"></div>' +
            '<div class="oc-modal-panel" role="dialog" aria-modal="true" aria-labelledby="tyModalTitle">' +
                '<div class="oc-modal-head">' +
                    '<div class="oc-modal-title" id="tyModalTitle">' + esc(title) + '</div>' +
                    '<button class="oc-modal-x" data-ty-action="close-modal" aria-label="关闭"' + (busy ? ' disabled' : '') + '>×</button>' +
                '</div>' +
                '<div class="oc-modal-body">' + body + '</div>' +
                '<div class="oc-modal-foot">' + footer + '</div>' +
            '</div>';

        if (S.modal === 'add-integration' && S.integrationStep === 'bind_gateway' && S.integrationQr) {
            var qrBox = document.getElementById('tyQrBox');
            if (qrBox) {
                if (window.HjQr && typeof window.HjQr.render === 'function') {
                    try {
                        window.HjQr.render(qrBox, S.integrationQr, { ecc: 'M' });
                    } catch (e) {
                        qrBox.textContent = '二维码生成失败，请使用下方「打开 HA 集成页面」完成扫码。';
                    }
                } else {
                    qrBox.textContent = '二维码组件未加载，请使用下方「打开 HA 集成页面」完成扫码。';
                }
            }
        }
    }

    function openModal(type) {
        if (S.busy) return;
        S.lastFocus = document.activeElement;
        S.modal = type;
        S.modalBusy = false;
        S.cancelling = false;
        S.modalError = null;
        S.installConfirm = false;
        // 同步入口本身已经是一次显式点击；打开确认框时直接预勾选，
        // 避免第二次“看似点了同步、其实只是打开弹窗”的空操作。
        // 仍需用户再点「确认同步」才会发写请求，不绕过最终确认。
        S.syncConfirm = type === 'sync';
        renderModal();
    }

    // 取消 config flow 是写操作，必须等后端确认（404 也视为已清理）才关闭弹窗。
    // 失败时保留 flow_id / 旧状态并显示可重试错误，避免把临时 MQTT 客户端和
    // Tuya 云网关留在 HA 内存里直到重启。
    async function closeModal() {
        if (S.modalBusy) return;
        if (S.modal === 'add-integration' && S.integrationFlow) {
            var flowId = S.integrationFlow;
            S.cancelling = true;
            S.modalBusy = true;
            S.modalError = null;
            renderModal();
            try {
                await request('integration/flow/cancel', {
                    method: 'POST', body: { flow_id: flowId }, timeout: 20000,
                });
            } catch (e) {
                S.modalBusy = false;
                S.cancelling = false;
                S.modalError = '取消失败：' + (e.message || String(e)) +
                    '。配置流程仍保留，请再次点击「取消」或关闭按钮重试。';
                renderModal();
                return;
            }
            S.modalBusy = false;
            S.cancelling = false;
        }
        clearIntegrationState();
        S.modal = null;
        S.modalError = null;
        S.installConfirm = false;
        S.syncConfirm = false;
        renderModal();
        if (S.lastFocus && typeof S.lastFocus.focus === 'function') {
            try { S.lastFocus.focus(); } catch (e) { /* ignore */ }
        }
    }

    // ------------------------------------------------------------------ 交互

    function openIntegrations() {
        window.open(window.location.origin + '/config/integrations/dashboard', '_blank', 'noopener');
    }

    function onRootClick(event) {
        var target = event.target.closest ? event.target.closest('[data-ty-action]') : null;
        if (!target) return;
        var action = target.getAttribute('data-ty-action');
        if (action === 'refresh') refresh();
        else if (action === 'clear-restart') {
            ackRestartNotice();
        }
        else if (action === 'install') openModal('install');
        else if (action === 'open-sync') openModal('sync');
        else if (action === 'open-setup') openModal('setup');
        else if (action === 'add-integration') openAddIntegration();
        else if (action === 'open-integrations') openIntegrations();
    }

    function onModalClick(event) {
        var target = event.target.closest ? event.target.closest('[data-ty-action]') : null;
        if (!target) return;
        var action = target.getAttribute('data-ty-action');
        if (action === 'close-modal') closeModal();
        else if (action === 'confirm-install') confirmInstall();
        else if (action === 'confirm-sync') confirmSyncTuya();
        else if (action === 'confirm-add-integration') confirmAddIntegration();
        else if (action === 'add-integration') openAddIntegration();
        else if (action === 'open-integrations') openIntegrations();
    }

    function onModalChange(event) {
        var target = event.target;
        if (!target || !target.getAttribute) return;
        if (target.getAttribute('data-ty-change') === 'install-confirm') {
            S.installConfirm = !!target.checked;
            var button = document.querySelector('#tyModalRoot [data-ty-action="confirm-install"]');
            if (button) button.disabled = S.modalBusy || !S.installConfirm;
        } else if (target.getAttribute('data-ty-change') === 'sync-confirm') {
            S.syncConfirm = !!target.checked;
            var syncButton = document.querySelector('#tyModalRoot [data-ty-action="confirm-sync"]');
            if (syncButton) syncButton.disabled = S.modalBusy || !S.syncConfirm;
        } else if (target.getAttribute('data-ty-change') === 'integration-api-key') {
            S.integrationApiKey = target.value || '';
        }
    }

    function init() {
        if (S.initialized) return;
        S.initialized = true;
        var host = document.createElement('div');
        host.id = 'tyModalRoot';
        host.className = 'oc-modal-root';
        host.hidden = true;
        document.body.appendChild(host);
        var root = document.getElementById('tuyaRoot');
        if (root) root.addEventListener('click', onRootClick);
        host.addEventListener('click', onModalClick);
        host.addEventListener('change', onModalChange);
        document.addEventListener('keydown', function (event) {
            if (event.key === 'Escape' && S.modal && !S.modalBusy) closeModal();
        });
    }

    window.TuyaLife = { init: init, refresh: refresh };

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', init);
    } else {
        init();
    }
})();
