/*
 * 涂鸦 / 智能生活页签 —— 慧尖开窗器 × Tuya Cloud HA Bridge
 *
 * 只调用加载项自己的 /api/tuya/ 助手（nginx 反代到容器 127.0.0.1:11000），
 * 不直接碰 HA Core，也不在浏览器里保存任何凭据。
 *
 * 上游 Tuya Cloud HA Bridge 的配置流程在 HA 自己的集成向导里完成
 * （API Key → 虚拟网关二维码 → 涂鸦 App 扫码 → App 网关面板添加子设备）。
 * 本页只做：状态检测、内置快照安装（需显式确认）、步骤指引与本机开窗器清单。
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
        modal: null,          // null | 'install' | 'setup'
        modalBusy: false,
        modalError: null,
        installConfirm: false,
        justInstalled: false,
        lastFocus: null,
        initialized: false,
    };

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
            var data = null;
            try { data = await response.json(); } catch (e) { data = null; }
            if (!response.ok) {
                var message = (data && (data.error || data.message)) || ('请求失败（HTTP ' + response.status + '）');
                var error = new Error(message);
                error.status = response.status;
                error.code = data && data.code;
                throw error;
            }
            return data || { ok: true };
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

    async function refresh() {
        if (S.loading) return;
        S.loading = true;
        S.error = null;
        render();
        try {
            var status = await request('status', { timeout: 25000 });
            S.status = status;
            var bridge = status.bridge || {};
            var entries = bridge.entries || [];
            if (status.ha_version_ok && bridge.installed && entries.length) {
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
            await refresh();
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
            '<div class="card oc-card">' +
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
                    ? '<div class="oc-hint">提示：本页内置快照 v' + esc(b.vendor_version) + ' 与已安装 v' + esc(b.version) + ' 不同；本页不会自动覆盖已装版本。</div>'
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
                '<p class="oc-hint">安装后需要 <b>重启 Home Assistant</b>；重启后到「设置 → 设备与服务 → 添加集成」搜索 ' +
                    '<code>Tuya Cloud HA Bridge</code>。本加载项不会自动替你安装。</p>' +
            '</div>';
    }

    function setupStepsHtml(compact) {
        var steps = '' +
            '<ol class="oc-steps">' +
                '<li><b>先取 API Key</b>：登录 <a href="https://tuya.ai/" target="_blank" rel="noopener noreferrer">tuya.ai</a>，' +
                    '按提示用涂鸦 App 扫码登录，进入 <b>API Key 管理</b> 创建并复制 API Key。' +
                    '（上游 README 的入口说明不准确；官方 issue #4 里用户实测的入口是 tuya.ai 控制台。）' +
                    'API Key 与账号区域有关，中国大陆账号对应区域前缀 <code>sk-AY</code>。</li>' +
                '<li><b>在 HA 里创建虚拟网关</b>：设置 → 设备与服务 → 添加集成 → 搜索 <code>Tuya Cloud HA Bridge</code> → ' +
                    '粘贴 API Key → 提交。生成后 HA 会显示绑定二维码。</li>' +
                '<li><b>涂鸦 App 扫码</b>：用涂鸦智能 / 智能生活 App（<b>≥ 7.6.0</b>）扫一扫，添加虚拟网关。' +
                    '扫完<b>必须回到 HA 向导点「提交」</b>；没点「提交」就直接关页，App 里的网关会不可用。</li>' +
                '<li><b>在 App 里添加子设备</b>：打开涂鸦 App 的虚拟网关面板 → 添加子设备 → 勾选要同步的 HA 设备（如本页下方的开窗器）。</li>' +
            '</ol>';
        if (compact) return '<details class="oc-details"><summary>创建虚拟网关的步骤（首次使用）</summary>' + steps + '</details>';
        return steps;
    }

    function setupCardHtml() {
        var b = S.status.bridge || {};
        return '' +
            '<div class="card oc-card">' +
                '<div class="oc-card-title">第二步 · 在 HA 里创建涂鸦虚拟网关</div>' +
                '<p class="oc-p">Tuya Cloud HA Bridge 已安装' +
                    (S.justInstalled ? '，但需要先<b>重启 Home Assistant</b> 让它加载' : '') +
                    '，还没有虚拟网关条目。请按下面的向导操作；完成后刷新本页。</p>' +
                setupStepsHtml(false) +
                '<div class="oc-btnrow">' +
                    '<button class="btn btn-primary btn-sm" data-ty-action="open-integrations">打开 HA 集成页面</button>' +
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
                    '<button class="btn btn-ghost btn-sm" data-ty-action="open-integrations">打开 HA 集成页面</button>' +
                '</div>' +
                '<p class="oc-p">已在 HA 配置条目里找到这些 Tuya Cloud HA Bridge 网关。' +
                    '网关的在线状态与已添加的子设备列表由涂鸦云/App 管理，本页只能读到 HA 侧的条目。</p>' +
                '<div class="oc-chips">' + chips + '</div>' +
                setupStepsHtml(true) +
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

        if (S.modal === 'install') {
            title = '安装 Tuya Cloud HA Bridge（内置快照）';
            body = '' +
                '<p class="oc-p">将从加载项内置的源码快照（MIT，<b>v' + esc((S.status.bridge || {}).vendor_version || '') + '</b>）' +
                    '复制到 <code>/config/custom_components/tuya_cloud_ha_bridge/</code>。</p>' +
                '<ul class="oc-bullets">' +
                    '<li>这是涂鸦官方账号发布的 Home Assistant 自定义集成，使用涂鸦云做双向同步。</li>' +
                    '<li>若目标目录已存在，<b>不会覆盖</b>，请改用 HACS 管理版本。</li>' +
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
                '<p class="oc-hint">本页不读取、不保存你的涂鸦 API Key；它只由 HA 的 Tuya Cloud HA Bridge 集成处理。</p>';
            footer = '' +
                '<button class="btn btn-ghost btn-sm" data-ty-action="close-modal">完成</button>' +
                '<button class="btn btn-primary btn-sm" data-ty-action="open-integrations">去 HA 添加集成</button>';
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
    }

    function openModal(type) {
        if (S.busy) return;
        S.lastFocus = document.activeElement;
        S.modal = type;
        S.modalBusy = false;
        S.modalError = null;
        S.installConfirm = false;
        renderModal();
    }

    function closeModal() {
        if (S.modalBusy) return;
        S.modal = null;
        S.modalError = null;
        S.installConfirm = false;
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
        else if (action === 'install') openModal('install');
        else if (action === 'open-setup') openModal('setup');
        else if (action === 'open-integrations') openIntegrations();
    }

    function onModalClick(event) {
        var target = event.target.closest ? event.target.closest('[data-ty-action]') : null;
        if (!target) return;
        var action = target.getAttribute('data-ty-action');
        if (action === 'close-modal') closeModal();
        else if (action === 'confirm-install') confirmInstall();
        else if (action === 'open-integrations') openIntegrations();
    }

    function onModalChange(event) {
        var target = event.target;
        if (!target || !target.getAttribute) return;
        if (target.getAttribute('data-ty-change') === 'install-confirm') {
            S.installConfirm = !!target.checked;
            var button = document.querySelector('#tyModalRoot [data-ty-action="confirm-install"]');
            if (button) button.disabled = S.modalBusy || !S.installConfirm;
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
