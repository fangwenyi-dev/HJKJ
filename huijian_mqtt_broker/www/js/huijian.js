        const DOMAIN = 'window_controller_gateway';

        // v1.6.3：页头/页脚的初始版本号不再硬编码——脚本在 body 末尾，
        // 启动即与 CURRENT_VERSION 常量同步；之后 /api/version 拉到真实版本再刷新。
        // 旧实现硬编码 v1.5.1，/api/version 失败时页面永远显示过期版本号。
        document.getElementById('addonVersion').textContent = 'v' + CURRENT_VERSION;
        document.getElementById('footerVersion').textContent = 'v' + CURRENT_VERSION;
        const releaseVersion = document.getElementById('releaseVersion');
        if (releaseVersion) releaseVersion.textContent = CURRENT_VERSION;

        // Ingress 下页面路径形如 /api/hassio_ingress/<token>/index.html（或带尾斜杠），
        // 直连插件端口 10998 时为 /index.html。去掉最后一段得到部署基路径。
        const INGRESS_BASE = window.location.pathname.replace(/\/[^/]*$/, '/');
        // 各配置条目的网关 SN（控制操作后刷新设备用，避免空 SN 误匹配首个实体）
        const GATEWAY_SN_BY_ENTRY = {};
        // v1.7.12（第 6 轮审计 L-3）：entryId → 配对窗口截止时间戳。
        // startPairing 点亮"配对中"黄徽后，30s 静默刷新/2s 设备重建会把
        // 徽标覆写回 online/offline——60s 内用户看到"离线"会误判配对失败。
        // 窗口内 updateGatewayStatus 跳过非配对状态覆写。
        const PAIRING_UNTIL = {};
        // 审计 2026-09-30 B-7 配套：本轮渲染里被判"禁用/未 loaded"的条目集合。
        // 设备侧的三条入口（loadGateways 的重建循环、30s silentRefresh、配对/状态
        // 按钮的延时刷新）都会按 entryId 回头覆写 devices-<entryId>，只看 entry 对象
        // 的那份判据覆盖不到它们——卡片是 renderGatewayDisabled 建的，后续刷新并不知道
        // 它是禁用条目，于是照样长出一排点下去恒 4xx 的按钮。渲染与刷新共用这一份。
        const DISABLED_ENTRIES = {};
        // v1.8.5（审计 G-4）：entryId → "本轮是降级渲染，需整建一次"标记。
        // /states 取失败时设备瓷砖只能用空 states 渲染（拿不到 cover 能力属性），
        // 旧实现把这个"读不到"直接当成"机型不支持百分比定位"：瓷砖写死
        // 「不支持百分比定位」并删掉位置滑块，而恢复路径只更新既有元素、
        // 不重建 DOM ⇒ 假声明与滑块丢失**永不自愈**（只能手动 F5）。
        // 现在降级即登记，下一轮 silentRefresh 见到标记就升级为完整重建。
        const PENDING_REBUILD = {};
        // 审计 2026-09-30 B-7 的**失效条件**（本批复核补口）：上面那份集合只在
        // loadGateways 整建时清，而 silentRefresh 的重建判据此前只比 entry_id 集合——
        // "禁用→重新启用"和"启动期 setup_retry→loaded"都不改变 id 集合，于是卡片
        // 连同"这条目不可用"的判定一起陈旧：恒停在「条目未启用，暂不可用」零按钮，
        // 只有手动刷新/F5 能纠正（与 v1.7.55 那条 P0 同族——面板不自愈）。
        // ENTRY_SIG 记下"这张卡是按哪个形态渲染的"，形态一变即升级为整建。
        const ENTRY_SIG = {};
        // 渲染输入只留一份判据：loadGateways 记的和 silentRefresh 比的是同一个函数，
        // 两处各自拼字段迟早漂移。
        function entryRenderSig(entry) {
            return [entry.disabled_by || '', entry.state || '',
                    (entry.data && entry.data.gateway_sn) || ''].join('|');
        }
        // 审计 2026-09-30 G-1：配对收尾定时器的句柄必须存下来。旧写法两处
        // setTimeout 都不接句柄、startPairing 也没有重入闸，于是 30s 后再点一次
        // 「配对」时，**前一次**的 60s 回调会把新窗口（应到 t=95s）的 PAIRING_UNTIL
        // delete 掉并立刻重建列表 ⇒ 配对在服务端仍生效的 30 多秒里徽标显示"在线"，
        // 用户误判失败反复点击——正是 PAIRING_UNTIL 注释要防的场景。
        const PAIRING_TIMERS = {};
        // v2.2.1（Web 房间栏）：当前选中的房间、搜索文本、是否只看在线。
        // 房间数据不另存一份——设备注册表始终是唯一真源，卡片上的 data-room
        // 由 /devices 的 room 渲染，切房间只隐藏/显示既有卡片，不重建 DOM。
        const ROOM_STATE = {
            current: 'all',
            search: '',
            onlyOnline: false,
            // v2.3.0：设计稿「范围」分段——先看开窗器或先看其它 HA 设备，不改变房间计数。
            scope: 'all',
        };
        let ROOM_TAB_SIG = '';

        // v2.3.0：其它 HA 设备/场景数据。设备卡单独放在 #haDeviceGrid；房间栏
        // 同时统计开窗器与它们，场景/快捷则独立成顶部横栏（不占设备计数）。
        const HA_STATE = {
            devices: [],
            scenes: [],
            areaOrder: [],
            // loaded＝本进程至少成功载入过一次全屋目录（失败时 devices/scenes
            // 原样保留，不回退成空数组）；failed＝最近一次加载尝试失败。
            // 空态文案按这两态区分"还在加载/加载失败"与"真的没有设备"。
            loaded: false,
            failed: false,
            sig: '',
            // v2.5.3（W10）：DOM 级 diff 的内存账本。
            // layoutSig = 分组/顺序（设备增删、换组、顺序变才整片重建）；
            // sceneSig  = 场景数组；cards = entity_id → 上次渲染的 payload JSON。
            layoutSig: '',
            sceneSig: '',
            cards: {},
        };
        let _haRefreshInFlight = null;
        let _haForceNextRefresh = false;
        let _haForceTarget = null;
        // Web「设置房间」弹层：单例上下文/焦点来源/请求互斥。
        let _roomPickerCtx = null;
        let _roomPickerOpener = null;
        let _roomPickerBusy = false;
        // 面板房间栏的常用顺序；不在表里的房间沿用 HA 区域注册表顺序。
        // 设计稿 v3 的 客厅→展厅→会议室→办公室→厕所→测试区 由此稳定下来，
        // 不依赖 HA 区域对象在 JSON 里的插入顺序。
        const HA_ROOM_PREFERENCE = [
            '客厅', '餐厅', '厨房', '主卧', '次卧', '儿童房', '书房', '阳台',
            '展厅', '会议室', '办公室', '厕所', '卫生间', '测试区',
        ];

        // ========== 初始化 ==========
        async function init() {
            // 静态徽章先落当前内置版本（防 /api/version 失败时页面顶部空白/陈旧）
            document.getElementById('addonVersion').textContent = 'v' + CURRENT_VERSION;
            document.getElementById('footerVersion').textContent = 'v' + CURRENT_VERSION;
            if (releaseVersion) releaseVersion.textContent = CURRENT_VERSION;
            try {
                // v1.6.6：显式禁缓存——插件更新后浏览器启发式缓存仍供旧
                // version.json/index.html 导致页面版本号陈旧（1.6.4→1.6.5 实锤）
                const verResp = await fetchT(INGRESS_BASE + 'api/version', { cache: 'no-store' }, 8000);
                if (verResp.ok) {
                    const verData = await verResp.json();
                    // 3.0.2 B-3：只采纳纯数字段格式的版本号——畸形回包不得裸拼进
                    // innerHTML（同源 XSS 落点），也不得让 compareVersions 出 NaN 误亮徽章
                    const adoptedVer = String(verData.addon_version || '');
                    if (/^\d+(\.\d+)+$/.test(adoptedVer)) CURRENT_VERSION = adoptedVer;
                    document.getElementById('addonVersion').textContent = 'v' + CURRENT_VERSION;
                    document.getElementById('footerVersion').textContent = 'v' + CURRENT_VERSION;
                    if (releaseVersion) releaseVersion.textContent = CURRENT_VERSION;
                }
            } catch (e) { console.log('版本获取失败:', e); }
            await refreshAll();
            // v1.6.4：自动静默检查一次更新（只点亮徽章不打扰）。
            // v1.6.9：间隔 10→30 分钟；函数内含跨标签页去重 + 不可见跳过，
            // 多标签/后台页不再叠加 GitHub 匿名限流（60/h/IP）压力
            silentUpdateCheck();
            setInterval(silentUpdateCheck, 30 * 60 * 1000);
        }

        // ========== 刷新所有 ==========
        // v1.7.12（审计 L-4）：手动刷新/初始化共用入口补防重入——旧版无
        // 守卫，连点「刷新」或慢网络下 init 未完又触发，多轮 checkServiceStatus
        // + loadGateways 交错写同一容器 DOM（与 v1.6.10 N6 在 silentRefresh
        // 修过的同族），忙时直接忽略本次
        // v2.5.2（W9）：手动 refreshAll 与 30s silentRefresh 共用**同一把**在飞锁。
        // 此前两份布尔各管各的 ⇒ 自动轮询进行中手点刷新会双跑 loadGateways，
        // 两边都清空并重填 GATEWAY_SN_BY_ENTRY / DISABLED_ENTRIES / ENTRY_SIG，
        // 另一轮可能观察到半清空映射（重复重建/闪烁）。
        let _refreshRoundBusy = false;
        async function refreshAll(manual) {
            if (_refreshRoundBusy) return;
            _refreshRoundBusy = true;
            try {
                // v2.0.4（C）：手动/初始化刷新同样把三个互不依赖的探针并行；
                // 首屏不再被状态探针的慢请求串行拖住。
                const [, , loaded, haLoadedOk] = await Promise.all([
                checkServiceStatus(),
                loadRemoteControl(),
                loadGateways(),
                (typeof loadHaDevices === 'function' ? loadHaDevices() : Promise.resolve(false)),
                ]);
                // 只有手动刷新才弹失败 toast：初始化与 30s 周期轮询同样会走到这里，
                // 在那些路径上弹＝每隔半分钟刷一条用户无法消除的红条。全屋目录的
                // 持久失败由空态文案承担（syncRoomUI），这里只负责即时回执。
                if (manual === true && haLoadedOk === false) {
                    showToast('全屋设备目录刷新失败，请稍后重试', 'err');
                }
                // 2026-12-12（P2）：手动/初始化刷新成功后同样推进新鲜度。
                // 旧实现只在 silentRefresh 末尾 mark ⇒ 刚点完「更新」的面板
                // 仍挂着上一次的时间戳（超过 120s 还显示「已过期」），
                // 与事实相反。loadGateways 现在返回"本轮是否真拿到数据"。
                if (loaded) markPanelSynced();
            } finally {
                _refreshRoundBusy = false;
            }
        }

        // 页头刷新按钮在五个页签始终可见；按当前可见工作区刷新，不能只刷首页。
        // 平台页签各自持有 status/openers/流状态，由各自的 refresh() 统一更新。
        function refreshActiveTab() {
            var body = document.body;
            var classes = body && body.classList;
            try {
                if (classes && classes.contains('tab-huawei')
                        && window.HuaweiLife && typeof window.HuaweiLife.refresh === 'function') {
                    window.HuaweiLife.refresh();
                    return;
                }
                if (classes && classes.contains('tab-tuya')
                        && window.TuyaLife && typeof window.TuyaLife.refresh === 'function') {
                    window.TuyaLife.refresh();
                    return;
                }
                if (classes && classes.contains('tab-apple')
                        && window.AppleHome && typeof window.AppleHome.refresh === 'function') {
                    window.AppleHome.refresh();
                    return;
                }
                if (classes && classes.contains('tab-vivo')
                        && window.VivoLife && typeof window.VivoLife.refresh === 'function') {
                    window.VivoLife.refresh();
                    return;
                }
            } catch (e) { /* 助手不可用时退回首页刷新，不阻断按钮 */ }
            // 首页与小程序页的数据源都在 refreshAll（其中已含 loadRemoteControl）。
            refreshAll(true);
        }

        // ========== 远程控制（慧尖云）绑定信息 ==========
        // v1.7.37：只读集成侧视图 GET /api/window_controller_gateway/hub。取不到
        // 一律降级成"—"而不是留"检测中"——老的集成版本（<1.7.35）没有这条路由，
        // 主流程不能因此显示得像坏了；用户看到的应当是"未启用"。
        // v1.7.38：同一份数据顺带驱动本卡右侧的二维码（自动出现 / 点击刷新）。
        // v1.7.39（用户令）：二维码从页头 logo 旁挪进「远程控制」卡右侧（页头摆白底码太突兀）。
        // 二维码载荷：HUJIAN-BIND:<载荷版本>:<6 位码>——小程序侧解析同一格式（对不认识的
        // 版本只提示不绑定），所以版本位以后换协议时老版本不会误解。
        const BIND_PAYLOAD_PREFIX = 'HUJIAN-BIND:1:';
        // 成员称呼长度上限，与 hub_client.MEMBER_ALIAS_MAX_LEN 同值（两份，pytest 对账）。
        // 面板先截一次、加载项再截一次：两侧口径不一致时用户会看到"存进去的名字比填的短"。
        const MEMBER_ALIAS_MAX = 12;
        let _bindCode = '';
        // v2.5.4 后修：最近一次成功读到的巡查面视图。GET /hub 与三个写路由
        //（换码/改名/移除）都会带该字段；若遇到老回包缺字段，保留上次已知值
        // 而不是把 !cv 当成"未巡查"（那是"刚重启还没跑"的意思，会误报）。
        let _hubChannelVerify = null;
        let _copyTimer = null;
        // v1.9.9：设置抽屉的设备上下文登记表
        // （id → {entryId, dev, states, name, rev}）。
        // renderDevice 整建时与 loadDeviceState 每轮无感刷新时都会写回最新
        // dev/states（rev 随快照变化递增）；打开抽屉即从这里取，不必再打一次
        // /devices，既省一次往返，也不会出现"抽屉刚弹出时参数空白、一两秒后才
        // 填上"的空窗。旧实现只在 renderDevice 写，抽屉读到的是冻结的旧快照
        // （wind_lock_mode 真值永远停在打开前）。
        const DEVICE_CTX = {};
        // v1.9.9：开窗模式的"本机最后成功下发"记忆（id → 'tilt' | 'flat'）。
        // wind_lock_tilt / wind_lock_flat 是无状态 button 实体；但 cover 的
        // attributes.wind_lock_mode 自集成 v2.1.1 起真实下发（0=内倒 1=平开），
        // 所以它只是真值缺失时的兜底，以及刚点完时在 ACK TTL 内压住旧真值的乐观显示。
        // 用户定案「默认内倒高亮，按过谁就高亮谁」仍保留为没有真值时的口径。
        // **不写 localStorage**：它只是"这次页面会话里我按过什么"，跨刷新保留
        // 会让用户在另一台窗上看到别台的旧选择。
        const WIND_LOCK_MEMO = {};
        // 成功下发的乐观覆盖必须有时限：设备未在时限内把 wind_lock_mode 真值
        // 改成新档（命令失败/设备没动），自动回落最新真值，不能永久高亮错档。
        // 12s 覆盖 2s 落定轮询的若干拍，又不会拖到 30s 常规轮询之后很久。
        const WIND_LOCK_ACK_TTL_MS = 12000;
        // 记下发成功那一刻的真值版本（DEVICE_CTX[id].truthRev）与时刻。
        // 真值版本只在 wind_lock_mode 真值实际改变时递增，不随 /devices
        // 每轮的新对象/新数组身份变化——否则点完平开后下一轮轮询就把 ACK
        // 当成"旧快照"而回退旧模式（本轮修掉的时序缺口）。
        const WIND_LOCK_ACK_REV = {};
        const WIND_LOCK_ACK_AT = {};
        // v2.0.2 ①（用户 2026-11-20 令：修「运动过程中刷新明显跟不上」）：
        // 命令下发后的"落定期"快刷。唯一的轮询是 30s 一圈，而物理行程只有
        // 10~15s ⇒ 命令后那一次 +2s 采样过去之后，用户最多要等 30s 才看见
        // 新位置，进度条是一跳一跳的。这里**不动 30s 基准**（后台空转那条
        // 纪律原样保留），只在"刚下发过命令"的窗口内把内部轮询收紧，窗口
        // 一到自动停摆，静止页面重新回到 30s 一格。
        // 为什么锚"命令后"而不是锚 opening/closing：cover.py 把 is_opening /
        // is_closing 恒钉 False（面板 st === 'opening' 那条分支因此是死码），
        // 运动态从 HA 侧根本读不到；本机能确知的信号只有"我刚按过"。
        const SETTLE_STEP_MS = 2000;      // 落定期内部轮询间隔
        const SETTLE_SPAN_MS = 24000;     // 落定期时长（> 最长物理行程，留余量）
        // v2.0.3（2026-12-12 P3）：截止/去重一律用**单调时钟**（performance.now）。
        // 旧实现用 Date.now：NTP/手工校时把钟往回拨，截止时间会被推到未来
        // （回拨 1h 就是 1h 的 2s 轮询），切回补刷的去重窗也会被压住。
        // performance.now() 不受墙钟调整影响；页面可见期它是单调递增的。
        const SETTLE_FAST_UNTIL = {};     // entryId → 截止时刻（performance 毫秒）
        let _settleTimer = null;          // 落定期自续 setTimeout 句柄
        // v2.0.3（2026-12-12 P3）：设备刷新串行队列 + 每 entry 在飞去重。
        // 落定期 2s 一拍，而一次 /devices+/states 在慢 HA 上可能 >2s；旧实现
        // 直接并发发请求，旧响应会后到并把新值覆盖回去（滑块回跳），
        // 30s silentRefresh 也能与落定期重叠。现在所有设备刷新共用一条
        // promise 链，同一 entry 在飞时不重复排队（下一拍直接复用结果）。
        let _deviceRefreshQueue = Promise.resolve();
        const _deviceRefreshInFlight = {};
        // v2.0.3（2026-12-12 P3）：降级整建的节流。PENDING_REBUILD 在 /states
        // 失败时登记，而落定期每 2s 都会看到它并再整建一次（24s 内最多 12 次
        // innerHTML 重建 = 手机端每 2s 闪一下）。只允许每 REBUILD_MIN_INTERVAL
        // 重试一次；真正的数据更新仍走无感路径。
        const REBUILD_MIN_INTERVAL = 10000;
        const REBUILD_LAST = {};
        // v2.0.2 ③：面板数据最后一次刷新的时刻（ms），驱动"网关与子设备"标题
        // 里那句新鲜度提示——后台标签切回来时，用户得先看见"刚才那段是旧的"，
        // 才不会被一瞬间的旧进度骗过去。
        let _panelSyncedAt = 0;
        let _lastKickAt = 0;              // 切回前台的补刷去重（visibilitychange 与 focus 常成对到达）

        function armSettleWindow(entryId) {
            if (!entryId) return;
            SETTLE_FAST_UNTIL[entryId] = performance.now() + SETTLE_SPAN_MS;
            if (_settleTimer === null) _settleTimer = setTimeout(settleTick, SETTLE_STEP_MS);
        }

        function settleTick() {
            _settleTimer = null;
            const now = performance.now();
            const live = [];
            for (const id of Object.keys(SETTLE_FAST_UNTIL)) {
                if (SETTLE_FAST_UNTIL[id] > now) live.push(id);
                else delete SETTLE_FAST_UNTIL[id];
            }
            if (!live.length) return;
            // 后台标签不空转：窗口到点后不再自续，切回来由 kickOnReturn 补一轮
            if (document.hidden) return;
            if (_refreshRoundBusy) { _settleTimer = setTimeout(settleTick, SETTLE_STEP_MS); return; }
            // 只刷落定期内的条目，且只走无感路径（不重建 DOM、不整页闪）。
            // updateGatewayDevices 内部有串行队列 + 在飞去重，2s 一拍不会叠请求。
            for (const id of live) updateGatewayDevices(id, GATEWAY_SN_BY_ENTRY[id] || '');
            _settleTimer = setTimeout(settleTick, SETTLE_STEP_MS);
        }

        function markPanelSynced() {
            _panelSyncedAt = Date.now();
            renderSyncTip();
        }

        function renderSyncTip() {
            const el = document.getElementById('panelSyncTip');
            if (!el) return;
            if (!_panelSyncedAt) {
                setTextIfChanged(el, '');
                setClassIfChanged(el, 'panel-sync-tip');
                return;
            }
            const age = Math.max(0, Math.round((Date.now() - _panelSyncedAt) / 1000));
            const stale = age > 120;
            const t = new Date(_panelSyncedAt);
            const pad = (n) => (n < 10 ? '0' + n : String(n));
            const stamp = pad(t.getHours()) + ':' + pad(t.getMinutes());
            setTextIfChanged(el, stale ? '· 更新于 ' + stamp + '（已过期）' : '· 更新于 ' + stamp);
            setClassIfChanged(el, 'panel-sync-tip' + (stale ? ' expired' : ''));
        }

        function kickOnReturn() {
            if (document.hidden) return;
            const now = performance.now();
            if (now - _lastKickAt < 1500) return;   // 同一次切回只补一轮
            _lastKickAt = now;
            renderSyncTip();                        // 先把"刚才那段是旧的"摆到用户眼前
            // 落定期还活着（用户看着窗运动时切走又切回）⇒ 把停掉的自续链接回来，
            // 否则这一段行程又退回 30s 一格。窗口已过则什么都不做。
            if (_settleTimer === null) {
                for (const id of Object.keys(SETTLE_FAST_UNTIL)) {
                    if (SETTLE_FAST_UNTIL[id] > now) {
                        _settleTimer = setTimeout(settleTick, SETTLE_STEP_MS);
                        break;
                    }
                }
            }
            silentRefresh();
            // 平台页签（华为/涂鸦/Apple/vivo）各自持有 status/pairing 等状态；从 HA 原生页
            // 或别的后台标签切回来时，不能只刷首页数据。否则 Apple 页仍显示旧的
            // PIN/二维码（HomeKit reload 后旧码已经失效），用户扫旧码必然失败。
            try {
                var classes = document.body && document.body.classList;
                if (classes && (classes.contains('tab-huawei')
                        || classes.contains('tab-tuya')
                        || classes.contains('tab-apple')
                        || classes.contains('tab-vivo'))
                        && typeof refreshActiveTab === 'function') {
                    refreshActiveTab();
                }
            } catch (e) { /* 平台助手不可用时保留首页刷新 */ }
        }

        function refreshBindQr() {
            refreshBindCode();   // 点击＝换一个新码（旧码过期后"只读刷新"刷不出可用的码）
        }

        /** 显式换新码（旧码当场作废，所以只能由用户点击触发，不做自动轮换）。
         *  老版本集成没有这条路由 → 退回只读刷新，别把页面显示成"读取失败"。*/
        async function refreshBindCode() {
            try {
                const resp = await haApi('/window_controller_gateway/hub/bindcode', 'POST');
                if (resp.status === 403) { showToast('此操作需要 HA 管理员权限', 'warn'); return; }
                if (!resp.ok) throw new Error('HA API ' + resp.status);
                const info = await resp.json();
                if (info && info.refreshOk) { applyHubStatus(info); return }
                await loadRemoteControl();
            } catch (e) {
                await loadRemoteControl();
            }
        }

        function renderBindQr(code) {
            const wrap = document.getElementById('hubQr');
            const box = document.getElementById('hubQrBox');
            const tip = document.getElementById('hubQrTip');
            if (!wrap || !box) return;
            if (!code || !window.HjQr) { wrap.hidden = true; return; }
            try {
                window.HjQr.render(box, BIND_PAYLOAD_PREFIX + code, { ecc: 'M' });
            } catch (e) {
                wrap.hidden = true;          // 生成失败宁可不摆——扫不出来的码比没有码更坏
                console.log('绑定码二维码生成失败:', e);
                return;
            }
            wrap.hidden = false;
            if (tip) tip.textContent = code;
        }

        /** 网关口径文案（纯函数，便于真跑）。
         *  一台时直接给 SN（沿用旧面板"一眼看到本机网关"的好处）；多台时给计数 +
         *  全部 SN——写单个 SN 会让人以为远程控制只管一台。 */
        function hubGatewayText(info) {
            const gws = (info && Array.isArray(info.gateways)) ? info.gateways : null;
            if (!gws || !gws.length) {
                const one = info && info.gatewaySn;
                return one ? String(one) : '—';
            }
            const devs = gws.reduce((n, g) => n + (g && g.deviceCount ? g.deviceCount : 0), 0);
            if (gws.length === 1) {
                return gws[0].sn + ' · ' + devs + ' 个子设备';
            }
            return gws.length + ' 台 · ' + devs + ' 个子设备（' +
                gws.map((g) => g.sn).join('、') + '）';
        }

        /** 连接槽兜底文案。为什么放在渲染处而不是塞进 hubErrorText：
         *  hub_client 的连接槽除两条语义码外全是裸异常文本
         *  （hub_client.py:582 `why = str(e) or 类名`、:612 `loop_<类名>`），
         *  hubErrorText 刻意不映射它们——把类名摆上面板只是噪声，而且两槽互不串味
         *  是有钉的不变量（test_v1746_panel_unique_funcs）。
         *  但"什么都不显示"更糟：客户只看到孤零零一句"未连接"，分不清是云端在发布、
         *  自家断网还是加载项坏了，唯一出口就是报障。故这里按"槽非空"给一条
         *  通用文案——判据只看有没有值，绝不回显值本身。
         *  「局域网控制不受影响」是事实：内置 broker 与 :9001 WS 网关不依赖云端。*/
        const HUB_CONN_GENERIC_TEXT =
            '云端暂时连不上（多为云端正在发布或本机网络不通）——局域网控制不受影响，本机会自动重试';

        /** 云通道**连接类**故障文案（纯函数，便于 node 真跑）。
         *  只映射 hub_client.last_error 的已知取值；未知的一律回 ''（不显示）——
         *  面板是给终端用户看的，把异常类名（RuntimeError 之类）摆上去只是噪声。
         *  未知非空码的兜底在渲染处（HUB_CONN_GENERIC_TEXT），别加到这里。
         *  换码/成员/踢人这类**操作**故障走 hubOpErrorText（两个槽分开，见下）。*/
        function hubErrorText(lastError) {
            switch (lastError) {
                case 'identity_rejected':
                    return '云端不认识本机身份，已自动重新注册——需要重新扫码绑定';
                case 'identity_rejected_loop':
                    return '云端反复拒绝本机身份，已停止重试（多见于 hub 多副本或注册表未持久化）';
                default:
                    return '';
            }
        }

        /** 云通道**操作类**故障文案（换码 / 成员 / 踢人）。
         *  值优先是 hub 回的真实 err（no_owner/members_full/rate_limited/…），
         *  只有拿不到 err 的网络降级才是本地值（bindcode_failed/members_unavailable）。
         *  为什么必须分开一个槽：混在连接类里时，一次瞬时换码失败会长期盖住
         *  identity_rejected_loop 这条最有诊断价值的信息，而且所有成功路径都不清它
         *  ⇒ 面板会在一张刚签发的有效码旁边一直喊"码可能已过期"。
         *  未知码回 ''（不显示）：终端用户看到裸英文码只是噪声。*/
        function hubOpErrorText(opError) {
            switch (opError) {
                case 'no_owner':
                    return '这处安装还没有主人：请先自己扫右边的二维码成为主人，再点「添加家人」';
                case 'members_full':
                    return '家庭成员已满，先移除一位才能再加';
                case 'rate_limited':
                    return '云端限流，请稍后再试';
                case 'registry_full':
                    return '云端实例表已满，暂时无法注册/换码——请联系慧尖';
                case 'superseded':
                    return '这次请求已被更新的请求取代，请重试';
                case 'bad_secret':
                    return '云端不认识本机凭据（注册表可能已重置），稍后会自动重新注册——需要重新扫码绑定';
                case 'unknown_instance':
                    return '云端已没有本机实例（注册表可能已重置），稍后会自动重新注册——需要重新扫码绑定';
                case 'identity_persist_failed':
                    // 审计 2026-10-05 D-1 补口：这个值的产生点（_ensure_registered 落盘失败）
                    // 早在 v1.7.56 就写了，但当时写的是连接槽、面板又不认这个码 ⇒ 用户侧
                    // 永远看不见。文案必须把"现在还活着、重启才作废绑定码"这个时间差说清。
                    return '本机没能保存云端身份（磁盘写入失败）：远程控制现在仍可用，但 HA 重启后'
                        + '会重新注册并作废所有人手上的绑定码——请先腾出磁盘空间，再让家人重新扫码';
                case 'unknown_member':
                    return '云端没有这位家人（可能已被移除），列表即将刷新';
                case 'owner_cannot_leave':
                    return '主人不能移除自己（否则这处安装就没人能管成员了）';
                case 'bindcode_failed':
                    // 不指认方向：现网取证过"云端 27 天没重启、坏的是用户那台机器的 DNS"，
                    // 而这一族的产生点只是"本机这趟 HTTP 没拿到结果"——可能是连不上、超时，
                    // 也可能是云端回了个认不出的状态。把原因写死成"云端坏了"＝推到别人身上，
                    // 用户就会等一个不会自己好的东西。类面钉：本文件不许再出现那句断言。
                    return '换绑定码失败（本机这趟没拿到云端的结果），页面上的码可能已过期';
                case 'bindcode_rejected':
                    return '云端拒绝换绑定码请求，稍后再试或点二维码重试';
                case 'bindcode_persist_failed':
                    return '新绑定码已生效但本机没能保存下来（磁盘写入失败）——HA 重启后这张码会失效，'
                        + '请确认二维码能刷新，并尽快让家人扫码';
                case 'hub_too_old_for_member_code':
                    return '云端 hub 版本过旧，暂不支持成员码';
                case 'members_unavailable':
                    return '家庭成员读取失败（本机这趟没拿到云端的结果），请稍后重试';
                case 'bad_body':
                    // v1.7.64（#6）：加载项自己产生的码——hub 回了 200 但响应体不是
                    // 对象（云函数返回空时云托管照样回 200 + null）。未知码走 default
                    // 回空串＝整条不显示，用户点了「添加家人/移除」会看到毫无反应。
                    return '云端返回的响应看不懂（不是预期对象），这次操作可能没生效——请稍后重试；反复出现请把本条上报';
                case 'op_failed':
                    // v1.7.65（第四轮复核 N2）：_set_op_error 的**兜底值**——调用方传进
                    // 来的 err 是空时才落到这里。它天生"没原因"，所以文案必须承认这点，
                    // 并把人指到能拿到原因的地方（HA 日志），而不是假装知道是网络问题。
                    return '这次操作没成功，云端也没给出原因——请稍后重试；反复出现请看 HA 日志的 hub 相关行';
                case 'members_rejected':
                    return '云端拒绝读取家庭成员，请稍后重试';
                case 'member_remove_failed':
                    return '移除家人失败（本机这趟没拿到云端的结果），请稍后重试';
                case 'member_remove_rejected':
                    return '云端拒绝移除这位家人';
                case 'member_rename_rejected':
                    return '这位家人已不在成员列表里（可能刚被移除），改名没保存';
                case 'member_rename_failed':
                    return '改名没保存（本机文件写入失败），详情看 HA 日志';
                default:
                    return '';
            }
        }

        /** 操作类错误里"本机这一趟没拿到云端结果"的那一族。
         *  判据是**产生点**，不是文案长相：这三个值只可能由 hub_client 里
         *  `except Exception` 的网络/超时降级写下（换码、成员、踢人各一处）。
         *  为什么要把它们单独分一档：断连的时候这一句必然为真（它是断连的下游症状），
         *  但它不是"当前原因"——当前原因只有连接类那一句说得出"可能是本机网络不通、
         *  局域网控制不受影响、本机会自动重试"。让症状压住病因，客户就会干等一个
         *  不会自己好的东西，然后报障。
         *  语义类（no_owner / members_full / owner_cannot_leave / bad_body …）不在这里：
         *  那些是"重试永远不会成功、得先做另一件事"的话，断连时也要先说。 */
        const HUB_TRANSIENT_OP_ERRORS = ['bindcode_failed', 'members_unavailable', 'member_remove_failed'];

        function hubOpErrorIsTransient(opError) {
            return HUB_TRANSIENT_OP_ERRORS.indexOf(opError) >= 0;
        }

        /** 顶部错误行的最终文案（纯函数＝渲染出口本身，便于 node 真跑整条优先级）。
         *  优先级（v1.9.3）：**语义类操作错误 → 连接类（已知码或通用兜底）→ 瞬态类操作错误**。
         *    语义类仍排第一：no_owner / members_full 那种"重试没用、得先做另一件事"的话，
         *    断连时也一样要先说，否则用户会一直点。
         *    瞬态类（本机这一趟没拿到云端结果）在断连时**让位给连接类**：它是断连的下游
         *    症状，压住病因就变成"叫用户等云端"，而云端好好的——现网取证过一例。
         *    但它仍排在"什么都不显示"之前：重连退避每一圈开头都会把 lastError 清空再试
         *    （hub_client 连接主循环），让位不能变成空屏。*/
        function hubErrorLine(info) {
            if (!info) return '';
            const opText = hubOpErrorText(info.lastOpError);
            const connText = hubErrorText(info.lastError) ||
                (info.lastError ? HUB_CONN_GENERIC_TEXT : '');
            const demote = !info.connected && hubOpErrorIsTransient(info.lastOpError);
            // 末级仍是三元而不是无条件兜底：`demote` 只在"断连 且 值属瞬态类"时为真，
            // 所以"没有故障"（op 为 null、lastError 也为空）时这里回 ''、整行继续隐藏。
            // 写成无条件 HUB_CONN_GENERIC_TEXT 就会在一切正常时挂一行"连不上"（反向臂已钉）。
            return (demote ? '' : opText) || connText || (demote ? HUB_CONN_GENERIC_TEXT : opText);
        }

        /** 有效期文案的分钟数：优先用服务端回的 TTL 秒数，缺失/非法才回落字面量。
         *  hub 改了有效期之后，硬编的"10 分钟"就是对用户说谎——他会照着去扫一张
         *  云端早已作废的码，然后只看到 code_invalid。*/
        function ttlMinutes(ttlSec, fallbackMin) {
            const n = Number(ttlSec);
            if (!isFinite(n) || n <= 0) return fallbackMin;
            return Math.max(1, Math.round(n / 60));
        }

        /** 成员列表是不是"读取失败"（网络/云端拒绝）——必须与"云端版本过旧"分成两句话，
         *  否则用户会去升级云端来修一个网络问题（或反过来以为云通道坏了）。*/
        function membersReadFailed(info) {
            const e = info && info.lastOpError;
            return e === 'members_unavailable' || e === 'members_rejected';
        }

        /** 成员区口径文案（纯函数，便于 node 真跑）。
         *  七种态必须分开：读不到（—）/ 老 hub 不支持（说清是云端版本旧）/ 读取失败且手上
         *  一条都没有（说清是没读到，稍后重试）/ 读取失败但还留着上次成功的列表（照报人数 +
         *  标注可能过期）/ **本进程从未读到过**（还不知道，不许说成"只有你一人"）/
         *  只有主人 / N 与上限。
         *  最后两条是刻意分的：读取失败时 `self.members` 仍是上次成功的值，用"读取失败"把
         *  人数顶掉＝把已知信息藏起来，而且下面照常渲染出的成员行会与这句话自相矛盾。*/
        function membersText(info) {
            if (!info || info.enabled === false) return '—';
            if (info.membersSupported === false) return '云端版本过旧，暂不支持';
            const list = Array.isArray(info.members) ? info.members : [];
            const max = info.membersMax || 8;
            if (membersReadFailed(info)) {
                return list.length ? (list.length + ' / ' + max + ' 人（列表可能已过期）') : '读取失败，稍后重试';
            }
            if (!list.length) {
                // "只有你一人"是一个**断言**，不是空列表的默认读法：本进程从没成功读过成员
                // （刚重启、或断连期间点过一次「添加家人」）时，空列表的含义是"还不知道"。
                // 把未知说成没人，用户会去重新解绑再扫一次码——那才是真事故。
                return info.membersLoadedAt ? '只有你一人' : '未同步（连上云端后自动读取）';
            }
            return list.length + ' / ' + max + ' 人';
        }

        function renderMemberQr(code) {
            const wrap = document.getElementById('hubMemberQr');
            const box = document.getElementById('hubMemberQrBox');
            const codeEl = document.getElementById('hubMemberCode');
            if (!wrap || !box) return;
            if (!code || !window.HjQr) {
                wrap.hidden = true;
                if (codeEl) codeEl.textContent = '';
                return;
            }
            try {
                // 载荷前缀与 owner 码**完全相同**：角色由 hub 按码查表决定，不写进载荷
                // （载荷无签名，写了也能被改；hub 查表才提不了权）
                window.HjQr.render(box, BIND_PAYLOAD_PREFIX + code, { ecc: 'M' });
            } catch (e) {
                wrap.hidden = true;          // 生成失败宁可不摆——扫不出来的码比没有码更坏
                console.log('成员码二维码生成失败:', e);
                return;
            }
            wrap.hidden = false;
            if (codeEl) codeEl.textContent = code;
        }

        function renderMembers(info) {
            const ul = document.getElementById('hubMembers');
            const empty = document.getElementById('hubMembersEmpty');
            const countEl = document.getElementById('hubMembersCount');
            const btn = document.getElementById('addMemberBtn');
            if (!ul || !countEl) return;
            const usable = !!info && info.enabled !== false;
            const supported = usable && info.membersSupported !== false;
            const readFailed = usable && membersReadFailed(info);
            // 从未读到过（本进程刚起、或断连期间一次都没成功）——与"读到了，确实没人"分开
            const neverLoaded = usable && !readFailed && !info.membersLoadedAt;
            const list = (usable && Array.isArray(info.members)) ? info.members : [];
            const max = (usable && info.membersMax) || 8;
            countEl.textContent = membersText(info);
            const leftEl = document.getElementById('hubMembersLeft');
            if (leftEl) {
                if (!usable) leftEl.textContent = '—';
                else if (!supported) leftEl.textContent = '成员名额不可用';
                else if (readFailed) leftEl.textContent = '成员名额读取失败';
                else leftEl.textContent = '剩余 ' + Math.max(0, max - list.length) + ' 个成员名额';
            }
            if (empty) {
                // 成员区只报"我这一趟读到了什么"，不再替用户判"是云端坏了还是本机不通"——
                // 那句归顶部错误行（它手里有连接类原因），两处各说各的才不会自相矛盾。
                empty.textContent = !usable ? '—'
                    : (!supported ? '云端 hub 版本过旧，暂不支持添加家人'
                        : (readFailed ? '成员列表读取失败，连上云端后自动重试'
                            : (neverLoaded ? '还没与云端同步过成员列表（连上后自动读取）'
                                : '只有你一人')));
                // 占位行只在**真的一条都没有**时出现：读取失败但还留着上次成功的列表时，
                // 下面照样会渲染出成员行，再叠一句"读取失败"就是同屏自相矛盾（陈旧这件事
                // 已由 membersText 挂在人数上：「N / 8 人（列表可能已过期）」）。
                empty.hidden = supported && list.length > 0;
            }
            // 满员 / 老 hub / 读不到状态都要禁用按钮：能点但必然失败，比不能点更让人困惑。
            // 读取失败（网络）不禁用——那是瞬时的，禁了用户反而以为功能没了。
            if (btn) {
                btn.disabled = !supported || list.length >= max;
                btn.title = !usable ? '读取不到云端状态'
                    : (!supported ? '云端 hub 版本过旧，暂不支持添加家人'
                        : (list.length >= max ? '家庭成员已满（' + max + ' 人），先移除一位才能再加'
                            : '生成一个 ' + ttlMinutes(usable && info.memberCodeTtlS, 10)
                              + ' 分钟有效的一次性成员码'));
            }
            ul.textContent = '';
            for (const m of list) {
                if (!m || !m.mid) continue;
                const li = document.createElement('li');
                const who = document.createElement('span');
                const masked = m.openidMasked || '—';   // 只有掩码：hub 从不回完整 openid
                const alias = (typeof m.alias === 'string' && m.alias) ? m.alias : '';
                // 一律按文本渲染：称呼是用户在面板上手打的自由文本，绝不能当标记语言解析
                who.textContent = alias || masked;
                who.className = 'hub-member-name';
                who.title = alias ? ('云端掩码 ' + masked) : '点「改名」给这位家人起个称呼';
                const rename = document.createElement('button');
                rename.type = 'button';
                rename.className = 'btn btn-ghost btn-mini';
                rename.textContent = '改名';
                rename.setAttribute('data-mid', String(m.mid));
                rename.onclick = function () { renameMember(String(m.mid), alias); };
                const kick = document.createElement('button');
                kick.type = 'button';
                kick.className = 'btn btn-ghost btn-mini';
                kick.textContent = '移除';
                kick.setAttribute('data-mid', String(m.mid));
                kick.onclick = function () { removeMember(String(m.mid)); };
                li.appendChild(who);
                li.appendChild(rename);
                li.appendChild(kick);
                ul.appendChild(li);
            }
        }

        /** 称呼规范化：控制符换空格、去首尾空白、截到上限。
         *  与 hub_client.clean_member_alias 同口径（跨语言两份实现，
         *  tests/test_v1754_member_alias.py 用同一批用例逐条对账）。*/
        function cleanMemberAlias(raw) {
            if (typeof raw !== 'string') return '';
            return raw.replace(/[\u0000-\u001f\u007f]+/g, ' ').trim().slice(0, MEMBER_ALIAS_MAX);
        }

        /** 改一位家人的本机称呼（v1.7.54）。留空＝清掉称呼、恢复显示云端掩码。
         *  名称只存这台 HA，不上云——hub 的成员记录根本没有名称字段。*/
        async function renameMember(mid, current) {
            if (!mid) return;
            const tip = '给这位家人起个称呼（最多 ' + MEMBER_ALIAS_MAX + ' 个字，留空则显示云端掩码）';
            let raw;
            try {
                raw = window.prompt(tip, current || '');
            } catch (e) {
                console.log('改名输入框打不开:', e);
                return;
            }
            if (raw === null) return;          // 取消＝什么都没发生
            const name = cleanMemberAlias(raw);
            try {
                const resp = await haApi('/window_controller_gateway/hub/members/rename',
                                         'POST', { mid: mid, name: name });
                if (resp.status === 403) { showToast('此操作需要 HA 管理员权限', 'warn'); return; }
                if (!resp.ok) throw new Error('HA API ' + resp.status);
                applyHubStatus(await resp.json());
                return;
            } catch (e) {
                console.log('成员改名失败:', e);
            }
            await loadRemoteControl();
        }

        /** 显式签发成员码（不受自动轮换与节流影响：这是主人的显式意图，
         *  自动轮换会把已经截图发出去的码作废）。*/
        async function refreshMemberCode() {
            try {
                const resp = await haApi('/window_controller_gateway/hub/bindcode', 'POST', { kind: 'member' });
                if (resp.status === 403) { showToast('此操作需要 HA 管理员权限', 'warn'); return; }
                if (!resp.ok) throw new Error('HA API ' + resp.status);
                applyHubStatus(await resp.json());
            } catch (e) {
                console.log('成员码签发失败:', e);
                await loadRemoteControl();
            }
        }

        async function removeMember(mid) {
            if (!mid) return;
            if (!confirm('移除后这位家人立刻失去远程控制权，确定？')) return;
            try {
                const resp = await haApi('/window_controller_gateway/hub/members/remove', 'POST', { mid: mid });
                if (resp.status === 403) { showToast('此操作需要 HA 管理员权限', 'warn'); return; }
                if (!resp.ok) throw new Error('HA API ' + resp.status);
                applyHubStatus(await resp.json());
                return;
            } catch (e) {
                console.log('移除成员失败:', e);
            }
            await loadRemoteControl();
        }

        /** 唯一渲染出口：GET 状态与 POST 换码都走这里，任何一条路径都不会漏渲染。*/
        function applyHubStatus(info, failed) {
            const dot = document.getElementById('hubDot');
            const statusEl = document.getElementById('hubStatus');
            const codeEl = document.getElementById('hubCode');
            const gwEl = document.getElementById('hubGateway');
            const gwDot = document.getElementById('hubGwDot');
            const expEl = document.getElementById('hubCodeExp');
            const errEl = document.getElementById('hubError');
            const connDetailEl = document.getElementById('hubConnDetail');
            if (!dot || !statusEl || !codeEl || !gwEl) return;
            // v1.9.1：巡查状态走视图字段，不走日志——现网实测 /api/hassio/core/logs 只回
            // WARNING 以上，每圈 INFO 留痕在用户与我都能读的通道里不可见（判据见
            // tests/test_channel_verify_surface.py 头注）。"未巡查"必须显式说出来，
            // 留空与"功能没做"在用户眼里同形。
            const verifyEl = document.getElementById('hubVerifyTip');
            if (verifyEl) {
                const hasFreshVerify = !!(info && typeof info === 'object'
                    && Object.prototype.hasOwnProperty.call(info, 'channelVerify')
                    && info.channelVerify && typeof info.channelVerify === 'object');
                if (hasFreshVerify) _hubChannelVerify = info.channelVerify;
                const cv = hasFreshVerify ? info.channelVerify : _hubChannelVerify;
                if (failed || !info) {
                    verifyEl.textContent = '巡查状态：未取得（读 /hub 视图失败）';
                    verifyEl.className = 'hub-code-exp';
                } else if (!cv) {
                    // 两种"不知道"分开说：失败/没字段 ≠ ran=False（未巡查）。
                    // 缺字段时不改写已缓存视图；从未拿到过也只说"未提供"。
                    verifyEl.textContent = '巡查状态：未提供（当前回包不含巡查状态）';
                    verifyEl.className = 'hub-code-exp';
                } else if (!cv.ran) {
                    verifyEl.textContent = '巡查状态：未巡查（本进程内 MQTT 通道巡查还没跑过——'
                        + '刚重启过会在条目加载时跑第一圈）';
                    verifyEl.className = 'hub-code-exp expired';
                } else {
                    const iv = typeof cv.intervalS === 'number' ? cv.intervalS : 0;
                    const age = cv.atIso
                        ? Math.max(0, Math.round((Date.now() - new Date(cv.atIso).getTime()) / 1000))
                        : null;
                    const stale = iv > 0 && age !== null && age > iv * 2;
                    verifyEl.textContent = '巡查状态：第 ' + cv.circles + ' 圈 · '
                        + (cv.verdict || cv.phase || '?') + ' · 卡片'
                        + (cv.cardUp ? '在挂' : '已清') + ' · '
                        + (age === null ? '时间未知' : age + ' 秒前')
                        + (stale ? ' ⚠ 已超两个节拍未更新，巡查可能已停' : '');
                    verifyEl.className = 'hub-code-exp' + (stale ? ' expired' : '');
                }
            }
            if (failed || !info || !info.enabled) {
                // 读取失败与"未启用"必须分开显示：故障伪装成正常态会让排障从第一步就走错
                // INT-1：非管理员读 /hub 收 403（adminRequired）——既不是故障也不是
                // 未启用，如实说「需要管理员账号」，家庭成员不再看到误导的"未启用"。
                const adminGate = !!(info && info.adminRequired);
                dot.className = 'dot ' + (failed ? 'dot-err' : 'dot-unknown');
                statusEl.textContent = failed ? '读取失败' : (adminGate ? '需要管理员账号' : '未启用');
                if (connDetailEl) {
                    connDetailEl.textContent = failed ? '读取失败'
                        : (adminGate ? '需要管理员账号' : '未启用');
                }
                codeEl.textContent = '------';
                gwEl.textContent = '—';
                if (gwDot) gwDot.className = 'dot dot-unknown';
                if (expEl) { expEl.textContent = ''; expEl.className = 'hub-code-exp'; }
                if (errEl) { errEl.textContent = ''; errEl.hidden = true; }
                _bindCode = '';
                renderBindQr('');
                renderMemberQr('');
                const memberCodeEl = document.getElementById('hubMemberCode');
                if (memberCodeEl) memberCodeEl.textContent = '';
                renderMembers(null);
                const memExp0 = document.getElementById('hubMemberExp');
                if (memExp0) memExp0.textContent = '';
                return;
            }
            dot.className = 'dot ' + (info.connected ? 'dot-ok' : 'dot-warn');
            statusEl.textContent = info.connected ? '已连接' : '未连接';
            if (connDetailEl) connDetailEl.textContent = info.connected ? '已连接 · 云端在线' : '未连接 · 云端离线';
            _bindCode = info.bindCode || '';
            codeEl.textContent = _bindCode || '------';
            // v2.0.7：函数仍返回完整口径（含全部 SN，便于真跑与测试），
            // 但右栏只有 340px，长串会把「纳管网关」那一格顶成多行。
            // 显示层只放摘要（2 台 · 13 个子设备），完整 SN 列表进 title。
            const _gwFull = hubGatewayText(info);
            gwEl.textContent = String(_gwFull).replace(/（[^（）]*）\s*$/, '');
            gwEl.title = _gwFull;
            const gwCount = (Array.isArray(info.gateways) && info.gateways.length) ||
                (info.gatewaySn ? 1 : 0);
            if (gwDot) gwDot.className = 'dot ' + (gwCount ? 'dot-ok' : 'dot-unknown');
            if (expEl) {
                // 码会过期：把"还剩多久/已经过期"摆出来，用户不用靠扫码失败来发现
                const sec = typeof info.bindCodeExpiresIn === 'number' ? info.bindCodeExpiresIn : null;
                if (!_bindCode) { expEl.textContent = ''; expEl.className = 'hub-code-exp'; }
                else if (info.bindCodeExpired || (sec !== null && sec <= 0)) {
                    expEl.textContent = '已过期，点右边的二维码换新码';
                    expEl.className = 'hub-code-exp expired';
                } else if (sec !== null) {
                    expEl.textContent = '剩余 ' + Math.max(1, Math.round(sec / 60)) + ' 分钟';
                    expEl.className = 'hub-code-exp';
                } else { expEl.textContent = ''; expEl.className = 'hub-code-exp'; }
            }
            if (errEl) {
                // 有原因就摆出来（哪怕长连是通的）：换码失败这类问题不会断开长连，
                // 但用户看到的就是一张扫不出来的死码，此前只能去翻 HA 日志。
                // 整条优先级在 hubErrorLine（唯一渲染出口）里定，本行只负责挂/藏。
                const why = hubErrorLine(info);
                errEl.textContent = why;
                errEl.hidden = !why;
            }
            // 有效期文案跟服务端回的 TTL 走（硬编"10 分钟"在 hub 改了 TTL 后就是假话）
            const ttlEl = document.getElementById('hubCodeTtl');
            if (ttlEl) ttlEl.textContent = ttlMinutes(info.bindCodeTtlS, 10) + ' 分钟';
            renderBindQr(_bindCode);
            // 成员区与成员码同样只在这里渲染（单一出口纪律：多出口＝总有一条路径漏渲染）
            renderMemberQr((info.memberCode && !info.memberCodeExpired) ? info.memberCode : '');
            renderMembers(info);
            const memExpEl = document.getElementById('hubMemberExp');
            if (memExpEl) {
                const memIn = typeof info.memberCodeExpiresIn === 'number' ? info.memberCodeExpiresIn : null;
                if (!info.memberCode) memExpEl.textContent = '';
                else if (info.memberCodeExpired || (memIn !== null && memIn <= 0)) memExpEl.textContent = '已过期，点「添加家人」换新码';
                else if (memIn === null || memIn < 0) memExpEl.textContent = '';
                else memExpEl.textContent = '剩余 ' + Math.max(1, Math.round(memIn / 60)) + ' 分钟';
            }
            const memTipEl = document.getElementById('hubMemberTip');
            if (memTipEl) {
                memTipEl.textContent = '家人用「慧尖助手」扫一扫；'
                    + ttlMinutes(info.memberCodeTtlS, 10) + ' 分钟内有效，扫完即失效';
            }
        }

        async function loadRemoteControl() {
            try {
                const resp = await haApi('/window_controller_gateway/hub');
                if (resp.status === 403) {
                    applyHubStatus({ enabled: false, adminRequired: true });
                    return;
                }
                if (!resp.ok) throw new Error('HA API ' + resp.status);
                applyHubStatus(await resp.json());
            } catch (e) {
                applyHubStatus(null, true);
                console.log('远程控制状态获取失败:', e);
            }
        }

        async function copyBindCode() {
            const btn = document.getElementById('copyCodeBtn');
            const codeEl = document.getElementById('hubCode');
            if (!_bindCode) return;
            let done = false;
            try {
                if (navigator.clipboard && navigator.clipboard.writeText) {
                    await navigator.clipboard.writeText(_bindCode);
                    done = true;
                }
            } catch (e) { done = false; }
            if (!done && codeEl && window.getSelection) {
                // 退路：剪贴板 API 在非安全上下文/权限策略下会被拒——选中文本让用户自己复制
                const range = document.createRange();
                range.selectNodeContents(codeEl);
                const sel = window.getSelection();
                sel.removeAllRanges();
                sel.addRange(range);
            }
            if (btn) {
                // 3.0.2 B-2：只更新文案 span。对整钮赋 textContent 会永久抹掉
                // SVG 图标（审计 Q-04 同族漏网）；无 span 的旧结构才回退整钮。
                const label = btn.querySelector('.btn-label') || btn;
                label.textContent = done ? '已复制' : '按 Ctrl+C';
                if (_copyTimer) clearTimeout(_copyTimer);
                _copyTimer = setTimeout(function () { label.textContent = '复制'; }, 1800);
            }
        }

        /** 新版「连接信息」的复制地址按钮：复制 MQTT 地址，失败给出明确提示。 */
        async function copyConnAddress() {
            const text = 'huijian.local:2022';
            try {
                if (navigator.clipboard && navigator.clipboard.writeText) {
                    await navigator.clipboard.writeText(text);
                    showToast('已复制 MQTT 地址', 'ok');
                    return;
                }
            } catch (e) { /* 非安全上下文下退回提示 */ }
            showToast('复制失败，请手动选中地址：' + text, 'warn');
        }

        // ========== 无感刷新（只更新状态值，不重建 DOM）==========
        // v1.6.10（审计 N6）：带超时仍可能上一周期未走完被 30s 定时器再入，
        // 并发周期会交错写 DOM/集合比对误判——防重入：忙则跳过本周期。
        // v2.5.2（W9）：与手动 refreshAll 共用 _refreshRoundBusy（见文件上方）。
        // v2.0.4（C）：网关条目集合/渲染形态检测抽成独立异步探针，与状态、
        // hub 两个探针并行；比对时**在响应回来后**再取一次 DOM，避免拿
        // await 之前的快照做判定（旧实现虽然是顺序的，但同样有这层时序）。
        async function _entrySetNeedsRebuild() {
            const container = document.getElementById('gatewayContainer');
            if (!container) return false;
            try {
                const resp = await haApi('/config/config_entries/entry?domain=' + DOMAIN);
                const gwItems = container.querySelectorAll('.gateway-item');
                if (!resp.ok) return gwItems.length === 0;
                const entries = await resp.json();
                const ids = new Set(entries.map(e => e.entry_id));
                const rendered = new Set(Array.from(gwItems).map(el => el.id.replace('gw-', '')));
                let same = ids.size === rendered.size;
                if (same) for (const id of ids) { if (!rendered.has(id)) { same = false; break; } }
                // 本批复核补口（B-7 缺的失效条件）：id 集合相同但**渲染形态**变了
                // （禁用↔启用、setup_retry/not_loaded↔loaded、条目换了 SN）同样必须
                // 整建。旧判据只看 id ⇒ 卡片连同 DISABLED_ENTRIES 的判定一起陈旧，
                // 用户看到的是"重新启用后网关永远没有按钮"，只能手动刷新/F5。
                // 签名缺失（这张卡不是 loadGateways 建的）按不一致处理——宁可多重建一次。
                if (same) for (const e of entries) {
                    if (ENTRY_SIG[e.entry_id] !== entryRenderSig(e)) { same = false; break; }
                }
                return !same;
            } catch (e) {
                // 检测失败不得阻断本轮设备状态刷新：有卡片视为"无增删"，
                // 无卡片才退回重建（旧行为）。
                return container.querySelectorAll('.gateway-item').length === 0;
            }
        }

        async function silentRefresh() {
            if (_refreshRoundBusy) return;
            _refreshRoundBusy = true;
            try {
            // v2.0.2 ③：先把「距上次成功刷新多久了」摆出来——本轮即使拉不动
            // HA，用户也能看见"这屏是旧的"，而不是把陈旧的进度当成现状。
            // 成功路径末尾再 markPanelSynced() 把它推成新时间。
            renderSyncTip();
            // v2.0.4（C）：状态 / hub / 条目集合三个探针互不依赖，并行；
            // 旧实现串行 await，慢探针会把整轮设备刷新一起拖后。
            const [, , needRebuild] = await Promise.all([
                checkServiceStatus(),
                loadRemoteControl(),
                _entrySetNeedsRebuild(),
                (typeof loadHaDevices === 'function' ? loadHaDevices() : Promise.resolve(false)),
            ]);
            // 遍历页面上已有的网关卡片，只更新设备状态
            const container = document.getElementById('gatewayContainer');
            if (!container) return;
            if (needRebuild) { const ok = await loadGateways(); if (ok) markPanelSynced(); return; }
            const gwItems = container.querySelectorAll('.gateway-item');
            if (gwItems.length === 0) return; // 无网关且无卡片：无事可做
            let allOk = true;
            for (const gwItem of gwItems) {
                const entryId = gwItem.id.replace('gw-', '');
                const gatewaySn = GATEWAY_SN_BY_ENTRY[entryId] || '';
                const ok = await updateGatewayDevices(entryId, gatewaySn);
                if (!ok) allOk = false;
            }
            // v2.0.2 ③：这一轮数据真的落地了 ⇒ 记新鲜度时刻（标题旁那句
            // 「更新于 hh:mm」跟着走）。放在成功路径末尾而不是开头：失败时
            // 时间戳不许前进，否则"看起来刚更新过"正是最坏的一种骗。
            // 2026-12-12（P2）：`updateGatewayDevices` 现在返回真实成败，
            // 只有每一台都读到 /devices 与 /states 才推进。
            if (allOk) markPanelSynced();
            } finally {
                _refreshRoundBusy = false;
            }
        }

        // ========== 检查服务状态 ==========
        async function _probeBrokerStatus() {
            // 1. MQTT Broker 状态 — nginx 直接返回，不依赖 HA API
            try {
                const resp = await fetchT(INGRESS_BASE + 'api/status', { cache: 'no-store' }, 8000);
                if (resp.ok) {
                    const data = await resp.json();
                    if (data.status === 'running') {
                        setStatusDot('mqttStatus', 'ok', '运行中');
                    } else {
                        setStatusDot('mqttStatus', 'err', '已停止');
                    }
                } else {
                    setStatusDot('mqttStatus', 'err', 'HTTP ' + resp.status);
                }
            } catch (e) {
                setStatusDot('mqttStatus', 'err', '无法连接');
            }
        }

        async function _probeIntegrationInstalled() {
            // 2. 网关集成检测 — 插件本地事实（run.sh 安装集成后写入 integration.json）。
            //    v1.7.31（D-3 注释订正）：旧注释"Core 会拒绝插件 token 报 401 故不
            //    经 /api/ha/"是 v1.6.3 时代陈旧叙事——本函数第 4 项与 haApi() 都在
            //    经 /api/ha/ 代理调 Core（nginx 注入 token）。用本地事实的真实理由：
            //    不依赖 HA 运行（HA 未起/重启窗口也能装、查集成落盘状态）。
            try {
                const resp = await fetchT(INGRESS_BASE + 'api/integration', { cache: 'no-store' }, 8000);
                if (!resp.ok) {
                    setStatusDot('integrationStatus', 'err', 'HTTP ' + resp.status);
                } else {
                    const info = await resp.json();
                    setStatusDot('integrationStatus', info.installed ? 'ok' : 'warn',
                        info.installed ? '已安装 v' + (info.version || '?') : '未安装');
                    // v2.1.1（审计 RT-09）：这里读的是磁盘 manifest（文件版本），
                    // 不代表 HA 里正在运行的集成代码。升级加载项但未重启 HA 时
                    // 文件已是新版、运行中仍是旧版；用 tooltip 把边界说清。
                    const el = document.getElementById('integrationStatus');
                    if (el) {
                        el.title = info.installed
                            ? '集成文件版本（升级加载项后需重启 HA，运行中的代码才会切到新版）'
                            : '';
                    }
                }
            } catch (e) {
                setStatusDot('integrationStatus', 'err', '无法读取');
            }
        }

        async function _probeBrokerClients() {
            // 3. MQTT 客户端连接数 — broker 实际连接数（broker_status.json 由后台循环刷新）
            // v1.7.12（第 6 轮审计 M-2）：更名「MQTT 客户端」并加悬停释义——
            // 该计数是 :2022 上全部 ESTABLISHED（LoRa 网关/桥/z2m/HA 集成
            // 混算），旧文案"HA MQTT 已连接"在 HA 条目凭据坏而网关仍连着的
            // 场景显示假绿灯（mqtt_not_available 类排障第一入口被误导）。
            try {
                const resp = await fetchT(INGRESS_BASE + 'api/broker', { cache: 'no-store' }, 8000);
                if (!resp.ok) {
                    setStatusDot('haMqttStatus', 'err', 'HTTP ' + resp.status);
                } else {
                    const info = await resp.json();
                    const n = Number(info.clients) || 0;
                    setStatusDot('haMqttStatus', n > 0 ? 'ok' : 'warn',
                        n > 0 ? '客户端在线 (' + n + ')' : '无客户端');
                    const tip = document.getElementById('haMqttStatus');
                    if (tip) tip.title = '内置 Broker :2022 上的全部 MQTT 连接数（LoRa 网关 / HA 集成 / 共存桥 / z2m 等混计）。'
                        + '此数只证明有客户端连着，不代表 HA 侧 MQTT 集成条目就绪——'
                        + '慧尖设备状态不更新且此数正常时，请到 HA「设置→设备与服务→MQTT」检查条目状态与凭据。';
                }
            } catch (e) {
                setStatusDot('haMqttStatus', 'err', '无法读取');
            }
        }

        async function _probeHaMqttChannel() {
            // 4. HA MQTT 通道 — HA Core 内 MQTT 集成条目就绪态（v1.7.29 用户拍板 C）。
            //    前三项都看不见这个断点：broker 在跑、集成已装、客户端计数与 HA 侧
            //    条目是否就绪无关（mqtt_not_ready 类现场事故的盲区）。
            try {
                const resp = await fetchT(INGRESS_BASE + 'api/ha/config/config_entries/entry?domain=mqtt', { cache: 'no-store' }, 8000);
                if (!resp.ok) {
                    setStatusDot('haMqttChannelStatus', 'err', 'HTTP ' + resp.status);
                } else {
                    const entries = await resp.json();
                    const mqtt = (Array.isArray(entries) ? entries : [])
                        .filter(e => e.domain === 'mqtt' && !e.disabled_by);
                    let st, tip;
                    if (!mqtt.length) {
                        st = ['err', '无条目'];
                        tip = 'HA 内没有 MQTT 集成条目——慧尖引导自动重试尚未落地'
                            + '（间隔 5 分钟起指数递增、封顶 1 小时，并在「设置→系统→问题」'
                            + '挂修复条目）。可等自愈，'
                            + '或手动添加 MQTT：127.0.0.1:2022 / ha_mqtt。';
                    } else if (mqtt.some(e => e.state === 'loaded')) {
                        st = ['ok', '就绪'];
                        tip = 'HA Core 的 MQTT 集成已连接内置 Broker（127.0.0.1:2022），网关上报可进入 HA。';
                    } else {
                        st = ['warn', '未就绪'];
                        tip = 'MQTT 条目存在但未加载完成（state=' + (mqtt[0].state || '?')
                            + '）——多为 broker 未起/凭据被拒/Supervisor 托管回写；'
                            + '慧尖自愈重试（间隔 5 分钟起指数递增、封顶 1 小时），'
                            + '也可在「设置→系统→问题」提交修复。';
                    }
                    setStatusDot('haMqttChannelStatus', st[0], st[1]);
                    const chanEl = document.getElementById('haMqttChannelStatus');
                    if (chanEl) chanEl.title = tip;
                }
            } catch (e) {
                setStatusDot('haMqttChannelStatus', 'err', '无法读取');
            }
        }

        function updateStatusSummary() {
            const el = document.getElementById('statusSummary');
            if (!el) return;
            const ids = ['mqttStatus', 'integrationStatus', 'haMqttStatus', 'haMqttChannelStatus'];
            let err = 0, warn = 0, ok = 0;
            for (const id of ids) {
                const valueEl = document.getElementById(id);
                const item = valueEl && valueEl.closest ? valueEl.closest('.status-item') : null;
                const dot = item ? item.querySelector('.dot') : null;
                const cls = dot ? String(dot.className || '') : '';
                if (cls.indexOf('dot-err') >= 0) err++;
                else if (cls.indexOf('dot-warn') >= 0) warn++;
                else if (cls.indexOf('dot-ok') >= 0) ok++;
            }
            let text = '检测中', cls = 'pill pill-neutral';
            if (err) { text = '有异常'; cls = 'pill bad'; }
            else if (warn) { text = '需检查'; cls = 'pill warn'; }
            else if (ok === ids.length) { text = '全部正常'; cls = 'pill ok'; }
            setTextIfChanged(el, text);
            setClassIfChanged(el, cls);
            // v2.9.9（dir-12）：顶栏「网关概览」胶囊的状态点跟随同一份探针结果，
            // 颜色语义与 #statusSummary 完全一致（ok 绿 / warn 琥珀 / err 红 / 中性灰）。
            const state = err ? 'err' : (warn ? 'warn' : (ok === ids.length ? 'ok' : 'neutral'));
            const gbtn = document.getElementById('gwOverviewBtn');
            if (gbtn) {
                gbtn.classList.remove('is-ok', 'is-warn', 'is-err', 'is-neutral');
                gbtn.classList.add('is-' + state);
                gbtn.setAttribute('data-state', state);
            }
        }

        async function checkServiceStatus() {  /* v1.6.22 定案：不展示 credentials 状态项——密码轮换须与
        LoRa 网关固件同步，终端用户无处置能力，提示只会造成困惑（UI 钉桩负向防复活）*/
            // v2.0.4（C）：四个探针互不依赖，并行执行。旧实现串行 await，
            // 任一 8s 超时都会把后面的状态项一起拖后（HA 重启窗口最坏 32s）。
            await Promise.all([
                _probeBrokerStatus(),
                _probeIntegrationInstalled(),
                _probeBrokerClients(),
                _probeHaMqttChannel(),
            ]);
            updateStatusSummary();
        }

        function setStatusDot(elementId, status, text) {
            const el = document.getElementById(elementId);
            if (!el) return;
            setTextIfChanged(el, text);
            const dot = el.parentElement && el.parentElement.querySelector('.dot');
            if (dot) setClassIfChanged(dot, 'dot dot-' + status);
        }

        // v2.0.4（D）：DOM 写入去重。落定期每 2s 重写 textContent/class/value，
        // 值没变也会触发浏览器布局/绘制（低端手机上表现为进度条附近轻微卡顿）。
        // 这四个 helper 只做"值变才写"，不改变任何显示语义。
        function setTextIfChanged(el, text) {
            if (el && el.textContent !== text) el.textContent = text;
        }

        function setClassIfChanged(el, cls) {
            if (el && el.className !== cls) el.className = cls;
        }

        function setValueIfChanged(el, val) {
            if (!el) return;
            if (String(el.value) !== String(val)) el.value = val;
        }

        function setAttrIfChanged(el, name, val) {
            if (el && el.getAttribute(name) !== val) el.setAttribute(name, val);
        }

        // ========== 带超时的 fetch 封装（v1.6.10 审计 N6；v1.6.12 第五轮审计修正）==========
        // 此前全部请求无 AbortController：HA Core 挂起时一次刷新周期可无限
        // 卡住并与 30s 定时器叠跑竞态。默认 12s：HA REST 慢查询容忍上限；
        // 本地 nginx 静态 JSON 8s；外部更新源（github/gitee 经代理）20s。
        // v1.6.12 两处修正：
        // ① abort reason 必须是 Error 对象——规范规定 fetch 以 reason 原值
        //    reject，字符串 reason 会让所有消费 e.message 的 toast 显示
        //    "undefined"（v1.6.10 用字符串，"显示人话"的目标实际未达成）；
        // ② 超时须覆盖 body 读取——原 .finally 在响应头到达即清定时器，
        //    代理"回头不 Body"时 resp.json() 无限悬挂，silentRefresh 防重入
        //    标志永不自愈。定时器延后到 json()/text() 结算再清理；调用方
        //    不读 body 时定时器自然到期（对已完成响应 abort 无害）。
        function fetchT(url, opts = {}, timeoutMs = 12000) {
            const ctrl = new AbortController();
            const timer = setTimeout(() => ctrl.abort(new Error('请求超时')), timeoutMs);
            const clearTimer = () => clearTimeout(timer);
            return fetch(url, Object.assign({}, opts, { signal: ctrl.signal }))
                .then(resp => {
                    const origJson = resp.json.bind(resp);
                    resp.json = () => origJson().finally(clearTimer);
                    const origText = resp.text.bind(resp);
                    resp.text = () => origText().finally(clearTimer);
                    return resp;
                })
                .catch(e => { clearTimer(); throw e; });
        }

        // ========== HA API 调用 ==========
        // v1.7.18（第 7 轮审计 BUG-18）：用户正在交互的滑块不回写——30s 静默
        // 刷新/控制后 2s 刷新与手指拖动重叠时，旧版无条件覆写 value 导致
        // thumb 跳回、设置静默丢失（toast 却已提示"已发送"）。松手 change 事件
        // 照常发控制，下轮刷新自然同步真值。
        // v1.7.64（第三轮复核 #9）：判据补第二条凭据。"拖动中滑块即 activeElement"
        // 只对鼠标/键盘成立——iOS Safari 不把焦点给非文本控件，手指拖 range 时
        // document.activeElement 仍是 body ⇒ 手机上一条没修。原生 input 事件在
        // 鼠标/触摸/键盘三种拖动下都逐帧派发（本页滑块旁标签实时跟着走靠的就是它），
        // 以它为交互凭据与拖动形态无关，且**不新增 pointer/touch 监听**——
        // v1.7.22「防误触纯 CSS、JS 不劫持滑块默认行为」的约定不破。
        // 保持窗只兜住"拖完到下一次刷新"这段（覆盖 2s 控制后刷新，30s 那轮照常同步真值）。
        const USER_INPUT_AT = new WeakMap();
        const USER_INPUT_HOLD_MS = 4000;
        function markUserInput(el) {
            if (el) USER_INPUT_AT.set(el, Date.now());
        }
        function userInteracting(el, force) {
            if (!el) return false;
            // 失败回滚等强制刷新路径必须忽略焦点/保持窗，不能把用户拖到的
            // 失败值留在屏幕上；正常轮询仍走交互保护。
            if (force === true) return false;
            if (document.activeElement === el) return true;
            const at = USER_INPUT_AT.get(el);
            return !!at && (Date.now() - at) < USER_INPUT_HOLD_MS;
        }
        async function haApi(path, method = 'GET', body = null) {
            const opts = { method, headers: { 'Content-Type': 'application/json' }, cache: 'no-store' };
            if (body) opts.body = JSON.stringify(body);
            return await fetchT(INGRESS_BASE + 'api/ha/' + path.replace(/^\//, ''), opts);
        }

        /** HA 调用失败时的**一句真话**（公用，2026-10-26）。
         *  后端"没做成"的统一口径是 raise HomeAssistantError ⇒ HA 回 400 + message；
         *  过去面板各臂自己写 `throw new Error('HA API ' + r.status)`，把"没做成"显示成
         *  一句状态码，客户只会以为功能坏了/或多点一次——而同一页 set_position 那臂早就
         *  在读响应体（另一套 text() 口径），三处三种写法正是本仓记过的"各写一份就总有一处漏"。
         *  取值次序：JSON `message` → 纯文本体（截 160）→ 退回 `HA API <status>`。
         *  showToast 走 textContent，无注入面；不回显请求体。
         *  WEB-294-1（本轮复审，Low）：旧版先 await r.json()——浏览器对非 JSON 体
         *  是先把 body 流读完再 JSON.parse 抛错，流已消费；随后 r.text() 必抛
         *  「Body is unusable: Body has already been read」被 catch 吞掉，第二级
         *  纯文本永不生效，detail 死在状态码。现改为**先 r.text() 读一次**，再对
         *  文本 JSON.parse 取 message；仅当文本为空/对象无 text() 时才兜底试一次
         *  json()（真实 Response 空体的流已被 text() 消费，json() 必抛并被捕获，
         *  落回状态码）——body 全程只消费一次，三级取值口径不变。*/
        async function haErrDetail(r) {
            let detail = 'HA API ' + (r && r.status);
            let text = '';
            try {
                text = await (r && r.text ? r.text() : '');
            } catch (e) { /* 读不到体就用状态码 */ }
            if (text) {
                try {
                    const body = JSON.parse(text);
                    const msg = body && (body.message || (body.error && body.error.message));
                    if (msg) return String(msg);
                } catch (e) { /* 不是 JSON，落到纯文本 */ }
                return text.length > 160 ? text.slice(0, 160) : text;
            }
            // 空体或无 text() 的对象（旧桩/包装响应）：只在此兜底读一次 json()。
            try {
                const body = await (r && r.json ? r.json() : null);
                const msg = body && (body.message || (body.error && body.error.message));
                if (msg) return String(msg);
            } catch (e) { /* 读不到体就用状态码 */ }
            return detail;
        }

        // ========== 加载网关列表 ==========
        async function loadGateways() {
            const container = document.getElementById('gatewayContainer');
            const roomGrid = document.getElementById('roomDeviceGrid');
            try {
                const resp = await haApi('/config/config_entries/entry?domain=' + DOMAIN);
                if (!resp.ok) throw new Error('HA API ' + resp.status);
                const entries = await resp.json();
                // v1.7.12（第 6 轮审计 L-10）：全量重建前清空三张渲染态映射——
                // 条目被删除后旧 key 永不清理，同 entryId 复用（HA reload
                // 偶发复用不回来，但残留脏映射会让静默刷新拿旧 SN 发控制）。
                // 审计 2026-09-30 B-7：禁用集合同一处在重建前清空——必须在这里清
                // 而不是在下面的填充循环之后，否则本轮的判定会被下一轮抹掉。
                // 本批复核：三行提到「空清单」早退**之前**——放在后面时条目被全删
                // 的那一轮三张表都还留着上一轮的键；形态签名同批加上。
                for (const k of Object.keys(GATEWAY_SN_BY_ENTRY)) delete GATEWAY_SN_BY_ENTRY[k];
                for (const k of Object.keys(DISABLED_ENTRIES)) delete DISABLED_ENTRIES[k];
                for (const k of Object.keys(ENTRY_SIG)) delete ENTRY_SIG[k];
                if (!entries || entries.length === 0) {
                    container.innerHTML = '<div class="empty-state"><div class="icon">📡</div><p>暂无网关</p><p class="hint">LoRa 网关上电后自动发现，或手动添加集成</p></div>';
                    if (roomGrid) {
                        roomGrid.innerHTML = '';
                        syncRoomUI();
                    }
                    return true;   // 拿到了"零网关"这个事实，算一轮成功
                }
                let html = '';
                let roomHtml = '';
                let enabledCount = 0;
                let ok = true;
                for (const entry of entries) {
                    ENTRY_SIG[entry.entry_id] = entryRenderSig(entry);
                    // v1.7.33：与 :176-177 的 MQTT 条目同口径——禁用条目不再当
                    // 正常网关渲染（旧版照常配控制按钮，点下去只会 HA 4xx，
                    // 徽标恒"未知"而用户无从知道是条目被禁用）。
                    if (entry.disabled_by || (entry.state && entry.state !== 'loaded')) {
                        const gwSn0 = (entry.data && entry.data.gateway_sn) || '未知';
                        DISABLED_ENTRIES[entry.entry_id] = true;
                        html += renderGatewayDisabled(entry.title || '慧尖网关', gwSn0,
                                                      entry.entry_id, entry.state,
                                                      entry.disabled_by);
                        continue;
                    }
                    const gwSn = (entry.data && entry.data.gateway_sn) || '未知';
                    const gwName = entry.title || '慧尖网关';
                    html += renderGateway(gwName, gwSn, entry.entry_id);
                    // 设备卡片容器放在统一的房间网格里；网关瓦片与设备列表
                    // 不再嵌套，设备才能跨网关按同一房间排进一个网格。
                    roomHtml += '<div class="device-list" id="devices-' + escapeHtml(entry.entry_id) + '"></div>';
                    enabledCount++;
                }
                if (enabledCount > 0) {
                    html += '<button class="gw-add" type="button" onclick="openGatewayPicker()">' +
                        '<span class="plus">＋</span>配对设备</button>';
                }
                container.innerHTML = html;
                if (roomGrid) {
                    roomGrid.innerHTML = roomHtml;
                    syncRoomUI();
                }
                for (const entry of entries) {
                    // 审计 2026-09-30 B-7：本循环原先遍历**全部** entries，把
                    // 上面判为禁用的条目也喂进 loadGatewayDevices——它按 id 覆写
                    // devices-<entryId>（renderGatewayDisabled 也建了这个容器），
                    // 于是"条目未启用，暂不可用"整块被换成 8 颗可点按钮（/devices
                    // 读设备注册表，条目禁用不影响注册表 ⇒ 必有数据）。同一张卡于是
                    // 灰徽标"已被用户禁用"配一排活按钮，点下去恒 4xx。
                    GATEWAY_SN_BY_ENTRY[entry.entry_id] = (entry.data && entry.data.gateway_sn) || '';
                    if (DISABLED_ENTRIES[entry.entry_id]) continue;
                    if (!(await loadGatewayDevices(entry.entry_id, GATEWAY_SN_BY_ENTRY[entry.entry_id]))) {
                        ok = false;
                    }
                }
                if (roomGrid) syncRoomUI();
                return ok;
            } catch (e) {
                // v1.7.18（第 7 轮审计 BUG-19）：区分超时/断连/权限——旧版
                // 12s 超时（HA 挂起/负载高）与 5xx 全提示"确保走侧边栏"，
                // 把用户引向错误排障方向。
                const _msg = String((e && e.message) || e);
                if (_msg.includes('HA API 401')) {
                    container.innerHTML = '<div class="empty-state"><div class="icon">⚠️</div><p>面板无权直接读取网关列表</p><p class="hint">请在 HA → 设置 → 设备与服务 → 「慧尖」集成中管理网关</p></div>';
                } else if (_msg.includes('请求超时')) {
                    container.innerHTML = '<div class="empty-state"><div class="icon">⏳</div><p>HA 响应超时</p><p class="hint">HA 可能正在启动或负载较高，请稍候，页面会自动重试</p></div>';
                } else {
                    container.innerHTML = '<div class="empty-state"><div class="icon">📡</div><p>无法连接 HA API</p><p class="hint">' + escapeHtml(_msg) + '（请确认 HA 正在运行、本页面经 HA 侧边栏打开）</p></div>';
                }
                container.innerHTML += '<div class="info-box"><h3>使用说明</h3><p>1. 重启 HA → 添加「慧尖」集成<br>2. 在网关设备上点击「配对」按钮添加子设备<br>3. 在 HA 设备页面控制子设备</p></div>';
                if (roomGrid) {
                    roomGrid.innerHTML = '';
                    syncRoomUI();
                }
                return false;
            }
        }

        function renderGateway(name, sn, entryId) {
            const safeName = escapeHtml(name);
            const safeSn = escapeHtml(sn);
            const safeEntryId = escapeHtml(entryId);
            const pairBadge = Date.now() < (PAIRING_UNTIL[entryId] || 0)
                // v1.7.18（BUG-17）：配对窗口内重建直接渲染黄徽；状态探针不会
                // 拿"检测中"盖掉仍在生效的配对窗口。
                ? '<span class="badge badge-warn" id="gw-status-' + safeEntryId + '">配对中</span>'
                : '<span class="badge badge-info" id="gw-status-' + safeEntryId + '">检测中</span>';
            return '<div class="gateway-item" id="gw-' + safeEntryId + '">' +
                '<div class="gateway-header" role="button" tabindex="0" ' +
                    'onclick="openGatewaySheet(\'' + jsAttr(entryId) + '\')" ' +
                    'onkeydown="if(event.key===\'Enter\'||event.key===\' \'){event.preventDefault();openGatewaySheet(\'' + jsAttr(entryId) + '\')};" ' +
                    'title="点击管理网关 / 配对子设备">' +
                '<div class="gw-id"><span class="gw-avatar" aria-hidden="true"></span><div class="gw-meta">' +
                '<span class="gateway-name">' + safeName + '</span>' +
                '<span class="gateway-sub">' +
                '<span class="gateway-room" id="gw-room-' + safeEntryId + '"></span>' +
                '<span class="gateway-count" id="gw-count-' + safeEntryId + '">—</span>' +
                '</span>' +
                '</div></div><div class="gw-tile-side">' +
                '<span class="gateway-sn">SN ' + safeSn + '</span>' +
                pairBadge +
                '<span class="gw-chev" aria-hidden="true">›</span></div>' +
                '</div>' +
                '</div>';
        }

        function renderGatewayDisabled(name, sn, entryId, state, disabledBy) {
            // v1.7.33：被禁用/未 loaded 的条目不当正常网关渲染——旧版照常给
            // 配对/状态按钮，点下去只会 HA 4xx，徽标恒"未知"而用户无从知道
            // 根因是条目被禁用（同页 MQTT 条目早已过滤 !disabled_by）。
            let why = '未知';
            if (disabledBy === 'user') why = '已被用户禁用';
            else if (disabledBy) why = '已被 ' + disabledBy + ' 禁用';
            else if (state && state !== 'loaded') why = '状态: ' + state;
            return '<div class="gateway-item is-disabled" id="gw-' + escapeHtml(entryId) + '">' +
                '<div class="gateway-header"><div class="gw-id"><span class="gw-avatar" aria-hidden="true"></span><div class="gw-meta">' +
                '<span class="gateway-name">' + escapeHtml(name) + '</span>' +
                '</div></div><div class="gw-tile-side">' +
                '<span class="gateway-sn">SN ' + escapeHtml(sn) + '</span>' +
                '<span class="badge badge-gray" title="条目未启用：' + escapeHtml(why) +
                '——请到 设置→设备与服务 启用后再操作">' + escapeHtml(why) + '</span>' +
                '</div></div>' +
                '<p class="gw-disabled-note">条目未启用，暂不可用</p>' +
                '</div>';
        }

        async function loadGatewayDevices(entryId, gatewaySn) {
            // 审计 2026-09-30 B-7：真正拦住三条路径的闸必须落在本函数入口——
            // 除 loadGateways 的重建循环外，30s silentRefresh（按已渲染卡片调
            // updateGatewayDevices，设备集合一变即升级为完整重建）与配对/状态的
            // 延时刷新都汇聚到这里，而它们手上只有 entryId、拿不到 entry 对象。
            if (DISABLED_ENTRIES[entryId]) return true;
            // v1.7.33：let + await 后重取——手动刷新/静默刷新/配对后重建会在
            // 让出点整体重建容器，旧引用写回落在孤儿节点上（列表停在 spinner
            // 直到下一轮 30s 自愈）。每次 await 后按 id 重取，取不到即放弃本轮。
            let deviceListEl = document.getElementById('devices-' + entryId);
            let statusEl = document.getElementById('gw-status-' + entryId);
            if (!deviceListEl) return false;
            try {
                const resp = await haApi('/window_controller_gateway/devices?config_entry_id=' + entryId);
                if (!resp.ok) throw new Error('HA API ' + resp.status);
                const devices = await resp.json();
                deviceListEl = document.getElementById('devices-' + entryId);
                statusEl = document.getElementById('gw-status-' + entryId);
                if (!deviceListEl) return false;
                if (!devices || devices.length === 0) {
                    // v2.2.1：空态统一由房间区给出（房间栏/搜索筛选都会影响可见性），
                    // 不再在每个网关容器里塞一条会跨房间漏出的 empty-hint。
                    deviceListEl.innerHTML = '';
                    // v1.7.12（第 6 轮审计 M-1）：'offline' 红标改 'unknown'——
                    // 本分支连网关设备都没有，gateway_online 无从读取，
                    // "无数据"≠"离线"。v1.7.11 awaiting 条目/在线但未配
                    // 子设备的网关此前必现假红「离线」。
                    updateGatewayStatus(statusEl, 'unknown');
                    if (document.getElementById('roomDeviceGrid')) syncRoomUI();
                    return true;   // 读到"零子设备"这个事实，算成功
                }
                let subDevices = [];
                let gwDevice = null;
                for (const dev of devices) {
                    if (dev.via_device_id) subDevices.push(dev);
                    else gwDevice = dev;  // 网关（parent）设备
                }
                const gwRoomEl = document.getElementById('gw-room-' + entryId);
                if (gwRoomEl) {
                    const gwRoom = gwDevice && typeof gwDevice.room === 'string'
                        ? gwDevice.room.trim() : '';
                    if (gwRoomEl.textContent !== gwRoom) gwRoomEl.textContent = gwRoom;
                }
                // 2026-08-28 修复：从网关设备 identifiers 提取真实 SN，
                // 更新网关卡片 SN 显示（解决 "SN: 未知"，无 SN 等待模式
                // 下 entry.data.gateway_sn 为空，但设备注册表中已有真实 SN）。
                let gwSn = gatewaySn || '';
                // v1.6.3：占位符「未知」不是真实 SN（调用方可能透传），视为空；
                // 回退提取按本集成 DOMAIN 匹配 identifiers，不再依赖 [0] 位置假设
                if (!gwSn || gwSn === '未知') gwSn = deviceSnOf(gwDevice) || '';
                if (gwSn) {
                    GATEWAY_SN_BY_ENTRY[entryId] = gwSn;
                    const snEl = document.querySelector('#gw-' + entryId + ' .gateway-sn');
                    if (snEl) snEl.textContent = 'SN ' + gwSn;
                }
                const embeddedStates = payloadHasStates(devices);
                try {
                    // v2.0.4：新集成的 /devices 已带 state/attributes，不再拉
                    // 全量 /states；老集成（无 state 键）保持原回退路径。
                    let states = [];
                    if (!embeddedStates) {
                        const stateResp = await haApi('/states');
                        if (!stateResp.ok) throw new Error('HA API ' + stateResp.status);
                        states = await stateResp.json();
                    }
                    deviceListEl = document.getElementById('devices-' + entryId);
                    statusEl = document.getElementById('gw-status-' + entryId);
                    if (!deviceListEl) return false;
                    // 网关在线状态：优先用 API 的 gateway_online 字段
                    // （mqtt_handler.connected 实时值 = 收到网关上报即在线），
                    // 不依赖 binary_sensor 实体（实体未创建/匹配失败时不再显示"未知"）。
                    let gwStatus = 'unknown';
                    if (gwDevice && typeof gwDevice.gateway_online === 'boolean') {
                        gwStatus = gwDevice.gateway_online ? 'online' : 'offline';
                    } else {
                        // 兼容旧 API：回退到 binary_sensor online 实体精确查找
                        // （v2.0.4：findEntityState 同时支持内嵌 state 与 states 数组）
                        const gwSensor = findEntityState(gwDevice, 'binary_sensor', 'online', states);
                        gwStatus = gwSensor ? (gwSensor.state === 'on' ? 'online' : 'offline') : 'unknown';
                    }
                    updateGatewayStatus(statusEl, gwStatus);
                    if (subDevices.length === 0) {
                        deviceListEl.innerHTML = '';
                        if (document.getElementById('roomDeviceGrid')) syncRoomUI();
                        return true;
                    }
                    let html = '';
                    for (const dev of subDevices) html += renderDevice(dev, entryId, states);
                    deviceListEl.innerHTML = html;
                    for (const dev of subDevices) loadDeviceState(dev, states);
                    if (document.getElementById('roomDeviceGrid')) syncRoomUI();
                    // v1.8.5（审计 G-4）：整建成功 ⇒ 清降级标记（否则每轮都整建）。
                    delete PENDING_REBUILD[entryId];
                    delete REBUILD_LAST[entryId];
                    return true;
                } catch (e) {
                    // 状态获取失败：仍用 API 的 gateway_online（若有）显示网关在线状态
                    if (gwDevice && typeof gwDevice.gateway_online === 'boolean') {
                        updateGatewayStatus(statusEl, gwDevice.gateway_online ? 'online' : 'offline');
                    } else {
                        updateGatewayStatus(statusEl, 'unknown');
                    }
                    if (subDevices.length === 0) {
                        deviceListEl.innerHTML = '';
                        if (document.getElementById('roomDeviceGrid')) syncRoomUI();
                        return false;   // /states 失败：没读到状态，本轮不算新鲜
                    }
                    let html = '';
                    for (const dev of subDevices) html += renderDevice(dev, entryId, []);
                    deviceListEl.innerHTML = html;
                    // v1.7.31（D-2）：降级重建后同样走单实体异步补拉——旧版
                    // 瓷砖冻结在"状态: 加载中"最长 30s（同 catch 网关徽标却有
                    // 降级处理，设备侧是漏网半边）。loadDeviceState 内部对
                    // 缺失实体有兜底，空 states 安全。
                    // v1.8.5（G-4）：`loadDeviceState(dev, [])` 是**同步**调用，
                    // 不是"异步补拉"（注释与 CHANGELOG 的旧表述不实，见 git
                    // 59c25af）——它只更新既有元素，不会把缺失的能力属性补回来。
                    // 所以这里额外登记整建标记，下一轮 silentRefresh 完整重建，
                    // 让"不支持百分比定位"与滑块状态回到真值。
                    PENDING_REBUILD[entryId] = true;
                    for (const dev of subDevices) loadDeviceState(dev, []);
                    if (document.getElementById('roomDeviceGrid')) syncRoomUI();
                    return false;   // 降级渲染：状态没读到，本轮不算新鲜
                }
            } catch (e) {
                deviceListEl.innerHTML = '<p class="err-text">加载设备失败: ' + escapeHtml(e.message) + '</p>';
                return false;
            }
        }

        // v2.0.3（2026-12-12 P3）：所有设备刷新统一走这条串行队列。
        // - 同一 entry 在飞时不重复排队（落定期 2s 一拍 + 30s 静默刷新 +
        //   命令后的 2s 刷新都可能同时命中同一张卡；旧实现并发发请求，
        //   旧响应后到会把新位置盖回去）。
        // - 不同 entry 之间也串行，避免一次 /states 全量被多份并发拉取。
        // 返回 _updateGatewayDevicesNow 的 boolean（本轮是否真拿到数据）。
        function updateGatewayDevices(entryId, gatewaySn, force) {
            // force：失败回滚必须真正读到新快照，不能被在飞的普通轮询吞掉。
            if (_deviceRefreshInFlight[entryId] && force !== true) return _deviceRefreshInFlight[entryId];
            const run = () => _updateGatewayDevicesNow(entryId, gatewaySn, force === true);
            // `.catch` 把异常收敛为 false：调用方有 await 的、也有 setTimeout
            // 里裸调的；后者没人接 rejection，不能把面板抛成 unhandled。
            const p = _deviceRefreshQueue.then(run, run).catch(() => false);
            _deviceRefreshInFlight[entryId] = p;
            p.then(() => {
                if (_deviceRefreshInFlight[entryId] === p) delete _deviceRefreshInFlight[entryId];
            });
            _deviceRefreshQueue = p;
            return p;
        }

        // 无感刷新：获取最新设备数据，只更新状态值，不重建 DOM
        // 与 loadGatewayDevices 的区别：不 innerHTML 重建，只 loadDeviceState 更新
        async function _updateGatewayDevicesNow(entryId, gatewaySn, force) {
            // 审计 2026-09-30 B-7：silentRefresh 是按**已渲染的卡片**遍历的，
            // 禁用卡片也在其中；不在此拦则每轮都为禁用条目白打 /devices（+ /states），
            // 且设备集合一旦变化就升级为重建——虽被 loadGatewayDevices 的闸挡回，
            // 请求已经发出去了。同一判据在两个入口都要生效。
            if (DISABLED_ENTRIES[entryId]) return true;
            // v1.7.55：let + await 后重取——与 loadGatewayDevices（:780-781）同款。
            // 此处原为 const，:926-927 给 const 重赋值抛 TypeError，被 :943 的 catch
            // 静默吞掉 ⇒ 网关徽标与逐设备状态更新永久执行不到（面板值冻结到手动 F5）。
            let deviceListEl = document.getElementById('devices-' + entryId);
            let statusEl = document.getElementById('gw-status-' + entryId);
            if (!deviceListEl) return false;
            try {
                const resp = await haApi('/window_controller_gateway/devices?config_entry_id=' + entryId);
                if (!resp.ok) return false;
                const devices = await resp.json();
                const embeddedStates = payloadHasStates(devices);
                if (!devices || devices.length === 0) {
                    // v1.6.6：服务端一个设备都没有、页面上却还渲染着设备行
                    // （整体被移除等）→ 升级为完整重建，否则残留行永不消失
                    if (deviceListEl.querySelector('.device-item')) {
                        return await loadGatewayDevices(entryId, GATEWAY_SN_BY_ENTRY[entryId] || gatewaySn);
                    }
                    return true;
                }
                let subDevices = [];
                let gwDevice = null;
                for (const dev of devices) {
                    if (dev.via_device_id) subDevices.push(dev);
                    else gwDevice = dev;
                }
                const gwRoomEl = document.getElementById('gw-room-' + entryId);
                if (gwRoomEl) {
                    const gwRoom = gwDevice && typeof gwDevice.room === 'string'
                        ? gwDevice.room.trim() : '';
                    if (gwRoomEl.textContent !== gwRoom) gwRoomEl.textContent = gwRoom;
                }
                let gwSn = gatewaySn || '';
                // v1.6.3：占位符「未知」不是真实 SN（调用方可能透传），视为空；
                // 回退提取按本集成 DOMAIN 匹配 identifiers，不再依赖 [0] 位置假设
                if (!gwSn || gwSn === '未知') gwSn = deviceSnOf(gwDevice) || '';
                if (gwSn) {
                    GATEWAY_SN_BY_ENTRY[entryId] = gwSn;
                    const snEl = document.querySelector('#gw-' + entryId + ' .gateway-sn');
                    if (snEl) snEl.textContent = 'SN ' + gwSn;
                }
                // v1.6.6：无感刷新兼管设备集合变化检测。旧逻辑只更新页面上
                // 已有的 dev-* 元素（新子设备没有对应 DOM，循环直接跳过），
                // 导致「集成里已出现的新设备，Web 界面永远等不到，只能手动
                // 刷新」。现在每轮比对服务端设备 id 集合与已渲染集合，
                // 有增/删即升级为 loadGatewayDevices 完整重建（该方法会
                // 重建设备列表 DOM 并渲染新行）。
                const serverIds = subDevices.map(d => d.id).sort().join(',');
                // .device-item 行 id 形如 dev-<rawId>；DOM 读取 el.id 返回
                // 属性解析后的原始 id（escapeHtml 编码已在解析时还原），
                // 与服务端 d.id 直接可比
                const renderedIds = Array.from(deviceListEl.querySelectorAll('.device-item'))
                    .map(el => el.id.slice('dev-'.length)).sort().join(',');
                // v2.2.1：房间归属也属于"设备集合"——HA 里把开窗器换区域时
                // 没有增删设备，但房间栏/卡片归属必须立刻跟上；同样升级整建。
                const serverRooms = subDevices.map(d =>
                    (typeof d.room === 'string' ? d.room.trim() : '')).join(',');
                const renderedRooms = Array.from(deviceListEl.querySelectorAll('.device-item'))
                    .map(el => (el.getAttribute ? (el.getAttribute('data-room') || '') : '')).join(',');
                // v1.8.5（审计 G-4）：上一轮是 /states 失败的降级渲染 ⇒ 即使 id
                // 集合未变也必须整建一次。否则"不支持百分比定位"的假声明与丢失的
                // 位置滑块永远回不来（只更新既有元素，不会重建能力判据）。
                if (serverIds !== renderedIds || serverRooms !== renderedRooms) {
                    // 设备集合真变了：新设备必须尽快出现，不节流。
                    REBUILD_LAST[entryId] = performance.now();
                    return await loadGatewayDevices(entryId, gwSn || gatewaySn);
                }
                if (PENDING_REBUILD[entryId]) {
                    // 2026-12-12（P3）：PENDING_REBUILD 在 /states 失败时登记，
                    // 落定期每 2s 都看到它就会每 2s 整建一次（24s 内 12 次
                    // innerHTML = 手机端每 2s 闪一下）。整建本身不是无感路径，
                    // 只允许每 REBUILD_MIN_INTERVAL 重试一次。
                    // 节流窗内**不 return**：继续走下面的 /states 无感更新，
                    // 否则这 10s 里位置/状态也会被一起冻住（修闪屏不能拿数据
                    // 新鲜度换）。首次（REBUILD_LAST 无记录）必须放行。
                    const _last = REBUILD_LAST[entryId];
                    if (_last === undefined
                        || performance.now() - _last >= REBUILD_MIN_INTERVAL) {
                        REBUILD_LAST[entryId] = performance.now();
                        return await loadGatewayDevices(entryId, gwSn || gatewaySn);
                    }
                    // fall through：本轮只做无感状态更新
                }
                try {
                    // v2.0.4：新集成已把 state/attributes 并进 /devices，
                    // 不再拉全量 /states；老集成保持回退。
                    let states = [];
                    if (!embeddedStates) {
                        const stateResp = await haApi('/states');
                        if (!stateResp.ok) return false;
                        states = await stateResp.json();
                    }
                    deviceListEl = document.getElementById('devices-' + entryId);
                    statusEl = document.getElementById('gw-status-' + entryId);
                    if (!deviceListEl) return false;
                    let gwStatus = 'unknown';
                    if (gwDevice && typeof gwDevice.gateway_online === 'boolean') {
                        gwStatus = gwDevice.gateway_online ? 'online' : 'offline';
                    } else {
                        const gwSensor = findEntityState(gwDevice, 'binary_sensor', 'online', states);
                        gwStatus = gwSensor ? (gwSensor.state === 'on' ? 'online' : 'offline') : 'unknown';
                    }
                    updateGatewayStatus(statusEl, gwStatus);
                    // 只更新已有设备元素的状态，不重建 DOM
                    for (const dev of subDevices) {
                        const devEl = document.getElementById('dev-' + dev.id);
                        if (devEl) loadDeviceState(dev, states, force === true);
                    }
                    if (document.getElementById('roomDeviceGrid')) syncRoomUI();
                    return true;
                } catch (e) {
                    if (gwDevice && typeof gwDevice.gateway_online === 'boolean') {
                        updateGatewayStatus(statusEl, gwDevice.gateway_online ? 'online' : 'offline');
                    }
                    return false;
                }
            } catch (e) { return false; /* 静默失败，不干扰用户；本轮不推进新鲜度 */ }
        }

        function updateGatewayStatus(el, status) {
            // v1.6.3：卡片可能被重渲染移除（await 后 DOM 已换），空引用防护
            if (!el) return;
            // v1.7.12（审计 L-3）：配对窗口内不覆写黄徽（见 PAIRING_UNTIL 定义处）。
            // 需要立即改写（失败回退 unknown 等）的调用方先删窗口。
            if (status !== 'pairing') {
                const _eid = (el.id || '').replace('gw-status-', '');
                if (Date.now() < (PAIRING_UNTIL[_eid] || 0)
                        && el.classList.contains('badge-warn')) return;
            }
            if (status === 'online') { setClassIfChanged(el, 'badge badge-ok'); setTextIfChanged(el, '在线'); }
            else if (status === 'pairing') { setClassIfChanged(el, 'badge badge-warn'); setTextIfChanged(el, '配对中'); }
            else if (status === 'offline') { setClassIfChanged(el, 'badge badge-err'); setTextIfChanged(el, '离线'); }
            else { setClassIfChanged(el, 'badge badge-gray'); setTextIfChanged(el, '未知'); }
        }

        function renderDevice(dev, entryId, states) {
            const devName = dev.name_by_user || dev.name || '未命名设备';
            const devId = dev.id;
            const sn = deviceSnOf(dev) || '未知';
            // v2.2.1：房间名来自 /devices 的 room（HA 设备注册表 area_id 派生）。
            // 空串＝未分房；房间栏没有打开（所有设备都未分房）时由 CSS 隐藏。
            const roomLabel = typeof dev.room === 'string' ? dev.room.trim() : '';
            const roomAreaId = typeof dev.area_id === 'string' ? dev.area_id : '';
            // 房间标签同时也是「设置房间」入口：不新增卡片按钮占位，避免手机双列
            // 卡片被三颗图标挤掉设备名；设置抽屉里另有显式「设置房间」按钮。
            const roomChip = '<button type="button" class="room-chip' + (roomLabel ? '' : ' unassigned') + '"' +
                ' data-room-picker="1" data-room-kind="gateway"' +
                ' data-room-device-id="' + escapeHtml(String(devId)) +
                '" data-room-entry-id="' + escapeHtml(String(entryId)) +
                '" data-room-area-id="' + escapeHtml(roomAreaId) +
                '" data-room-current-name="' + escapeHtml(roomLabel) +
                '" data-room-device-name="' + escapeHtml(devName) +
                '" title="设置房间" aria-label="设置房间"' +
                ' onclick="if(event.detail>1){event.preventDefault();return;}openRoomPickerFromButton(this)"' +
                ' ondblclick="event.stopPropagation()">' +
                escapeHtml(roomLabel || '未分配') + '</button>';
            const supportsWindLock = sn.startsWith('5005');
            const coverEntity = findEntityState(dev, 'cover', 'cover', states);
            // v1.7.33：移除 online 实体判据——子设备永无 binary_sensor online
            // 实体（全集成唯一 online 传感器挂在网关设备上），该分支恒假；
            // 圆点真值源在 loadDeviceState（v1.7.31 D-1：status 传感器）。
            const batteryEntity = findEntityState(dev, 'sensor', 'battery', states);
            const speedEntity = findEntityState(dev, 'number', 'speed', states);
            const strengthEntity = findEntityState(dev, 'number', 'strength', states);
            const rawPos = coverEntity ? coverEntity.attributes.position : undefined;
            const currentPos = (rawPos === undefined || rawPos === null) ? '--' : rawPos;
            const safeName = escapeHtml(devName);
            const safeSn = escapeHtml(sn);
            const safeDevId = escapeHtml(devId);
            const safeEntryId = escapeHtml(entryId);
            // v1.9.8：首屏占位也显示换算后的百分比。旧版这里把原始伏数直接拼进
            // 状态串，与刷新后的百分比文案会打架，用户会以为没生效。
            const batteryText = escapeHtml(batteryTextOf(batteryEntity, coverEntity));
            // v1.9.9：速度/力度的取值、区间、单位与展示统一收进设置抽屉
            // （renderDeviceSettings），卡片只留一行只读摘要。
            // 设备上下文登记：抽屉按 id 反查 entryId/名称/最近一次 states，
            // 打开即渲染，不必再打一次 /devices（省一次往返，也不会有"刚
            // 打开时参数是空的、等两秒才出现"的空窗）。
            rememberDeviceCtx(entryId, dev, states, devName);

            // === 顶部行：设备信息 + 管理按钮（设置/改名） ===
            // v2.0.5：Apple HIG 风格设备瓦片。设置/改名仍然是两个真实入口
            // （测试钉住"设置必须在改名左侧"），但收成 32px 图标按钮，
            // 把横向空间留给设备名；双击名称仍然保留为加速器。
            const _svgUp = '<svg class="ctrl-icon" viewBox="0 0 24 24" aria-hidden="true"><path d="m6 14 6-6 6 6"/></svg>';
            const _svgDown = '<svg class="ctrl-icon" viewBox="0 0 24 24" aria-hidden="true"><path d="m6 10 6 6 6-6"/></svg>';
            const _svgStop = '<svg class="ctrl-icon" viewBox="0 0 24 24" aria-hidden="true"><rect x="7" y="7" width="10" height="10" rx="2"/></svg>';
            const _svgGear = '<svg class="mini-icon" viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.7 1.7 0 0 0 .34 1.88l.06.06-2.83 2.83-.06-.06a1.7 1.7 0 0 0-1.88-.34 1.7 1.7 0 0 0-1 1.55V21h-4v-.08a1.7 1.7 0 0 0-1.1-1.55 1.7 1.7 0 0 0-1.88.34l-.06.06-2.83-2.83.06-.06A1.7 1.7 0 0 0 4.6 15a1.7 1.7 0 0 0-1.55-1H3v-4h.08a1.7 1.7 0 0 0 1.55-1.1 1.7 1.7 0 0 0-.34-1.88l-.06-.06 2.83-2.83.06.06A1.7 1.7 0 0 0 9 4.6a1.7 1.7 0 0 0 1-1.55V3h4v.08a1.7 1.7 0 0 0 1 1.55 1.7 1.7 0 0 0 1.88-.34l.06-.06 2.83 2.83-.06.06A1.7 1.7 0 0 0 19.4 9c.24.6.82 1 1.47 1H21v4h-.08c-.66 0-1.24.4-1.52 1Z"/></svg>';
            const _svgPencil = '<svg class="mini-icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M4 20h4l10.5-10.5a2.1 2.1 0 0 0-3-3L5 17v3Z"/><path d="m13.5 6.5 4 4"/></svg>';
            // v2.0.6：内倒沿用「风」图标——内倒的用途就是上沿通风，这是控制语境里
            // 最容易被读懂的隐喻（icons.md › Best practices「familiar visual metaphors」），
            // 具体语义由 aria-label / title 补足（同页「Provide alternative text labels」）。
            const _svgTilt = '<svg class="ctrl-icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M3 8h11a3 3 0 1 0-3-3M3 12h15a3 3 0 1 1-3 3M3 16h8"/></svg>';
            let html = '<div class="device-item" id="dev-' + safeDevId + '" data-devstate="unknown" data-room="' +
                escapeHtml(roomLabel) + '" data-ha-search="' +
                escapeHtml(devName + ' SN: ' + sn + ' 开窗器') + '">' +
                '<div class="device-top">' +
                '<div class="device-info"><div class="device-name dev-name" title="双击打开设置" ondblclick="openDeviceSettings(\'' + jsAttr(devId) + '\')">' +
                '<span class="dev-dot dot-unknown" id="dev-dot-' + safeDevId + '"></span>' +
                '<span class="dev-name-text">' + safeName + '</span>' + roomChip + '</div>' +
                '<div class="device-sn">SN: ' + safeSn + '</div></div>' +
                '<div class="device-actions">' +
                '<button class="btn btn-slate btn-icon" type="button" data-device-settings="1" title="设置：速度 / 力度 / 模式 / 移除" aria-label="设置" onclick="openDeviceSettings(\'' + jsAttr(devId) + '\')">' + _svgGear + '<span class="sr-only">设置</span></button>' +
                '<button class="btn btn-slate btn-icon" type="button" title="重命名设备" aria-label="改名" onclick="renameDevice(\'' + jsAttr(devId) + '\',\'' + jsAttr(entryId) + '\',\'' + jsAttr(devName) + '\')">' + _svgPencil + '<span class="sr-only">改名</span></button>' +
                '</div></div>' +
                '<div class="device-status" id="dev-state-' + safeDevId + '">加载中' + (batteryText ? ' | ' + batteryText : '') + '</div>';

            // === 位置主读数 + 开窗器签名视觉「会打开的窗」（海天活水融合 UI）===
            // 大号数字承担第一眼信号（dir-4 英雄数字）；左侧紧凑窗视觉（dir-5
            // .window/.frame/.sash 结构）：内倒模式窗扇上沿内倾 rotateX、平开模式
            // 侧向推开 rotateY，开度驱动角度。新增视觉，不替换下方滑块/按钮。
            // 初始 transform 按首屏位置/模式内联烘焙；轮询/拖动由 syncWindowVisual 刷新。
            // 初始模式直接读 cover 实体真值 wind_lock_mode（0=内倒 1=平开），不引入
            // 额外函数依赖（renderDevice 会被隔离单测抽出跑）；乐观态/真值刷新由
            // loadDeviceState → syncWindowVisual（windLockModeOf）兜底。
            const wlRaw0 = coverEntity && coverEntity.attributes ? coverEntity.attributes.wind_lock_mode : undefined;
            const winMode0 = (supportsWindLock && wlRaw0 === 1) ? 'flat' : 'tilt';
            const posNum0 = (currentPos === '--') ? 0 : Number(currentPos);
            const frac0 = Math.max(0, Math.min(100, isFinite(posNum0) ? posNum0 : 0)) / 100;
            const sashStyle0 = winMode0 === 'flat'
                ? 'transform-origin:left center;transform:rotateY(' + (-frac0 * 58).toFixed(1) + 'deg)'
                : 'transform-origin:bottom center;transform:rotateX(' + (frac0 * 52).toFixed(1) + 'deg)';
            html += '<div class="dev-hero" aria-live="polite">' +
                '<div class="win-vis" data-win-mode="' + winMode0 + '" aria-hidden="true">' +
                '<div class="win-frame"></div>' +
                '<div class="win-gap" style="opacity:' + (frac0 * 0.9).toFixed(2) + '"></div>' +
                '<div class="win-sash" style="' + sashStyle0 + '"><div class="win-handle"></div></div></div>' +
                '<div class="dev-hero-read">' +
                '<span class="dev-position-num" id="dev-pos-' + safeDevId + '">' + escapeHtml(currentPos) + '</span>' +
                '<span class="dev-position-unit">' + (currentPos === '--' ? '' : '%') + '</span>' +
                '<span class="dev-position-cap">位置</span></div></div>';

            // === 位置滑块（卡片上的唯一主控件，按机型能力渲染） ===
            // v1.7.33（全量审计）：位置滑块此前无条件渲染且 min/max 硬编码
            // 0-100，无视 cover.py 自 v1.7.21 起暴露的 attributes.position_capable
            // ——无百分比能力机型（未知前缀等）上滑块可拖、指令打到 LoRa 空口、
            // 服务回 200 而设备不动（假成功）。服务侧同批已补能力闸，此处
            // 消掉"可拖的假滑块"，能力属性成为唯一判据。
            // v1.8.5（审计 G-4）：`states` 为空是"读不到"，不是"不支持"。
            // 降级路径（/states 失败）传的是 []，旧实现照样按 posCapable=false
            // 渲染成能力判词「不支持百分比定位」并删掉滑块——假声明且不自愈。
            // v2.0.4（A）：内嵌状态路径也传 []，但 coverEntity 来自 /devices
            // 的实体 state；不能用"数组空"判读取失败，否则新集成每次整建都
            // 显示「读取中…」且滑块消失。判据改为"数组空 **且** 内嵌也找不到
            // cover 实体"。
            const statesEmpty = (!states || states.length === 0) && !coverEntity;
            const posCapable = !!(coverEntity && coverEntity.attributes
                && coverEntity.attributes.position_capable);
            html += '<div class="slider-group">';
            if (statesEmpty) {
                html += '<div class="slider-row"><span class="slider-label sr-only">位置</span>' +
                    '<span class="slider-value position-unknown" title="状态读取中：本轮未取到 /states，下一轮自动重建">读取中…</span></div>';
            } else if (posCapable) {
                html += '<div class="slider-row"><span class="slider-label sr-only">位置</span>' +
                    '<input type="range" class="position-slider" aria-label="位置" min="0" max="100" value="' + (currentPos === '--' ? 0 : escapeHtml(currentPos)) + '"' +
                    ' style="--p:' + Math.max(0, Math.min(100, isFinite(posNum0) ? posNum0 : 0)) + '%"' +
                    ' oninput="markUserInput(this);this.style.setProperty(\'--p\',this.value+\'%\');var n=this.closest(\'.device-item\').querySelector(\'.dev-position-num\');if(n)n.textContent=this.value;this.nextElementSibling.textContent=this.value+\'%\';syncWindowVisual(\'' + jsAttr(devId) + '\')"' +
                    ' onchange="controlDevicePosition(\'' + jsAttr(devId) + '\', this.value, \'' + jsAttr(entryId) + '\')">' +
                    '<span class="slider-value position-value sr-only">' + escapeHtml(currentPos) + (currentPos === '--' ? '' : '%') + '</span></div>';
            } else {
                html += '<div class="slider-row"><span class="slider-label sr-only">位置</span>' +
                    '<span class="slider-value position-na" title="该机型不支持百分比定位（position_capable=false）">不支持百分比定位</span></div>';
            }
            // 速度/力度滑块 v1.9.9 移入设置抽屉（见 openDeviceSettings）——卡片上
            // 只留一行只读摘要，信息不丢，误触面归零。
            html += '</div>';

            // === 参数摘要行：只读回显速度/力度，点整行进设置 ===
            // v2.0.6：两台实体都还没上报时整行不渲染——旧版会画出一整行
            // 「速度 -- · 力度 --」，既占高又制造"设备好像坏了"的错觉。
            const speedKnown = !!(speedEntity && speedEntity.state
                && speedEntity.state !== 'unknown' && speedEntity.state !== 'unavailable');
            const strengthKnown = !!(strengthEntity && strengthEntity.state
                && strengthEntity.state !== 'unknown' && strengthEntity.state !== 'unavailable');
            const hasSpeedCtl = speedKnown || strengthKnown;
            if (hasSpeedCtl) {
                html += '<button class="device-hint" type="button" title="打开设置：速度 / 力度 / 模式"' +
                    ' onclick="openDeviceSettings(\'' + jsAttr(devId) + '\')">' +
                    '<span class="device-hint-kv">速度 <b>' + escapeHtml(paramTextOf(speedEntity)) + '</b></span>' +
                    '<span class="device-hint-sep">·</span>' +
                    '<span class="device-hint-kv">力度 <b>' + escapeHtml(paramTextOf(strengthEntity)) + '</b></span>' +
                    '<span class="device-hint-go">›</span></button>';
            }

            // === 主控制区：纯符号圆钮 ===
            // v2.0.6（用户令「控制按钮只要符号」）：圆钮里不再放「开/停/关」
            // 文字，只留 ↑ ■ ↓——图标本身在控制语境里已是通用语汇
            // （icons.md › Best practices「familiar visual metaphors」），
            // 文字语义改由 aria-label / title 承担（同页「Provide alternative
            // text labels for custom interface icons」），读屏与悬停都能读出来。
            // 命中区不缩水：桌面 44×44；手机 4 颗均分仍有 41×41（> 28 下限）。
            // 5005 的「内倒」不再是另起一行的次级动作，而是第 4 颗同规格圆钮
            // ——两行结构此前让同排卡片按钮对不齐（高一行的那张把三颗圆钮顶高）。
            html += '<div class="dev-controls" data-cols="' + (supportsWindLock ? 4 : 3) + '">' +
                '<button class="ctrl-btn primary" type="button" aria-label="打开" title="打开" onclick="controlDevice(\'' + jsAttr(devId) + '\',\'open\',\'' + jsAttr(entryId) + '\')">' + _svgUp + '</button>' +
                '<button class="ctrl-btn" type="button" aria-label="暂停" title="暂停" onclick="controlDevice(\'' + jsAttr(devId) + '\',\'stop\',\'' + jsAttr(entryId) + '\')">' + _svgStop + '</button>' +
                '<button class="ctrl-btn danger" type="button" aria-label="关闭" title="关闭" onclick="controlDevice(\'' + jsAttr(devId) + '\',\'close\',\'' + jsAttr(entryId) + '\')">' + _svgDown + '</button>' +
                (supportsWindLock
                    ? '<button class="ctrl-btn tilt" type="button" aria-label="内倒" title="内倒（上沿内倾通风）" onclick="controlDevice(\'' + jsAttr(devId) + '\',\'a\',\'' + jsAttr(entryId) + '\')">' + _svgTilt + '</button>'
                    : '') +
                '</div>';

            html += '</div>'; // close device-item
            return html;
        }

        // ========== v2.3.0：其它 HA 设备卡 / 场景栏 ==========
        // 设计稿 v3 的“其它设备”卡片：外层仍是 .device-item，沿用房间栏的
        // data-room / .dev-dot / .dev-name-text / .device-sn 判据；视觉走
        // bento-card 类（行星色由 ha-devices.css 提供）。控制统一走 HA services，
        // 面板不持有也不会转发任何 HA 长期令牌。
        function haIconSvg(name) {
            var paths = {
                light: '<path d="M9 18h6"/><path d="M10 21h4"/><path d="M12 3a6 6 0 0 0-4 10.5c.6.5.9 1.2.9 2v.5h6.2v-.5c0-.8.3-1.5.9-2A6 6 0 0 0 12 3Z"/>',
                climate: '<path d="M12 2v20M4.2 6.5l15.6 11M19.8 6.5l-15.6 11"/><path d="m9 4 3 3 3-3M9 20l3-3 3 3"/>',
                media_player: '<path d="M8 5v14l11-7Z"/>',
            // v2.3.4 媒体控制图标（与 HA_POWER_SVG 同风格：24x24 描边）

                sensor: '<path d="M14 14.76V5a2 2 0 0 0-4 0v9.76a4 4 0 1 0 4 0Z"/>',
                scene: '<path d="m12 3 1.6 4.8L18 9.5l-4.4 1.7L12 16l-1.6-4.8L6 9.5l4.4-1.7Z"/><path d="m19 15 .7 2.1 2.1.7-2.1.7L19 20.5l-.7-2.1-2.1-.7 2.1-.7Z"/>',
                keypad: '<path d="m12 3 1.6 4.8L18 9.5l-4.4 1.7L12 16l-1.6-4.8L6 9.5l4.4-1.7Z"/><path d="m19 15 .7 2.1 2.1.7-2.1.7L19 20.5l-.7-2.1-2.1-.7 2.1-.7Z"/>',
                voice: '<rect x="9" y="3" width="6" height="11" rx="3"/><path d="M5 11a7 7 0 0 0 14 0"/><path d="M12 18v3"/><path d="M8 21h8"/>',
                // v2.3.9：新接入的七类 + 只读兜底
                cover: '<path d="M4 4h16v16H4z"/><path d="M4 9h16M4 14h16"/>',
                alarm: '<path d="M12 3 4 6v6c0 4.4 3.4 8.2 8 9 4.6-.8 8-4.6 8-9V6Z"/><path d="M12 8v5"/><path d="M12 16h.01"/>',
                switch: '<rect x="5" y="3" width="14" height="18" rx="3"/><circle cx="12" cy="8" r="1.6"/><path d="M9 15h6"/>',
                lock: '<rect x="5" y="10" width="14" height="10" rx="2.5"/><path d="M8.5 10V7a3.5 3.5 0 0 1 7 0v3"/>',
                fan: '<circle cx="12" cy="12" r="2"/><path d="M12 10c0-4 1.5-6 4-6s3 3.5.5 5.2M14 12c4 0 6 1.5 6 4s-3.5 3-5.2.5M12 14c0 4-1.5 6-4 6s-3-3.5-.5-5.2M10 12c-4 0-6-1.5-6-4s3.5-3 5.2-.5"/>',
                button: '<circle cx="12" cy="12" r="7.5"/><circle cx="12" cy="12" r="2.2"/>',
                input_boolean: '<rect x="3" y="7" width="18" height="10" rx="5"/><circle cx="16" cy="12" r="2.2"/>',
                binary_sensor: '<path d="M3 12h4l2-5 3 10 2.5-5H21"/>',
                other: '<circle cx="12" cy="12" r="3"/><path d="M12 4v3M12 17v3M4 12h3M17 12h3M6.3 6.3l2.1 2.1M15.6 15.6l2.1 2.1M17.7 6.3l-2.1 2.1M8.4 15.6l-2.1 2.1"/>',
                default: '<circle cx="12" cy="12" r="8"/>'
            };
            return '<svg viewBox="0 0 24 24" aria-hidden="true">' +
                (paths[name] || paths.default) + '</svg>';
        }

        var HA_POWER_SVG = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3v9"/><path d="M7.2 6.8a7 7 0 1 0 9.6 0"/></svg>';
        var HA_PLAY_SVG = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M8 5v14l11-7Z"/></svg>';
        var HA_PAUSE_SVG = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M9 5v14M15 5v14"/></svg>';
        // v2.3.9：窗帘开合 / 门锁两枚动作图标（24×24 描边，与上面同一风格）
        var HA_TOGGLE_SVG = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 8h13l-3-3M20 16H7l3 3"/></svg>';
        var HA_LOCK_SVG = '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="5" y="10" width="14" height="10" rx="2.5"/><path d="M8.5 10V7a3.5 3.5 0 0 1 7 0v3"/></svg>';

        // v2.3.4 媒体控制图标（与 HA_POWER_SVG 同风格：24×24 描边/填充混排）
        var HA_PREV_SVG = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M7 5v14" stroke="currentColor" stroke-width="2" stroke-linecap="round"/><path d="M19 5.6v12.8c0 .8-.9 1.3-1.6.9l-9.1-6.4a1 1 0 0 1 0-1.7l9.1-6.4c.7-.5 1.6 0 1.6.8Z"/></svg>';
        var HA_NEXT_SVG = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M17 5v14" stroke="currentColor" stroke-width="2" stroke-linecap="round"/><path d="M5 5.6v12.8c0 .8.9 1.3 1.6.9l9.1-6.4a1 1 0 0 0 0-1.7L6.6 4.8C5.9 4.3 5 4.8 5 5.6Z"/></svg>';
        var HA_VOL_SVG = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 9.5h3.2L12 5.5v13l-4.8-4H4Z"/><path d="M15.5 9a4.2 4.2 0 0 1 0 6" stroke="currentColor" stroke-width="1.6" fill="none" stroke-linecap="round"/><path d="M18 6.4a7.6 7.6 0 0 1 0 11.2" stroke="currentColor" stroke-width="1.6" fill="none" stroke-linecap="round"/></svg>';
        var HA_MUTE_SVG = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 9.5h3.2L12 5.5v13l-4.8-4H4Z"/><path d="M16 9.5l5 5M21 9.5l-5 5" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" fill="none"/></svg>';
        var HA_CLIMATE_MODES = {
            cool: '制冷', heat: '制热', fan_only: '送风', auto: '自动',
            dry: '除湿', off: '关闭'
        };

        function haModeLabel(mode) {
            return HA_CLIMATE_MODES[mode] || String(mode || '');
        }

        function haFanLabel(mode) {
            if (mode === 'auto') return '自动';
            var m = /^level(\d+)$/.exec(String(mode || ''));
            return m ? (m[1] + ' 档') : String(mode || '—');
        }

        function haNumberText(value) {
            if (value === null || value === undefined || value === '') return '—';
            var n = Number(value);
            if (!isFinite(n)) return String(value);
            return String(Math.round(n * 10) / 10);
        }

        function haSubText(d) {
            if (!d.online) return '不可用';
            if (d.domain === 'light') {
                return d.on ? ('开' + (d.level ? ' · ' + d.level + '%' : '')) : '关';
            }
            if (d.domain === 'climate') {
                if (d.on) {
                    return haModeLabel(d.mode) + ' · ' +
                        (d.target === null || d.target === undefined ? '开启' : haNumberText(d.target) + '°C');
                }
                return '关闭' + (d.target === null || d.target === undefined
                    ? '' : ' · ' + haNumberText(d.target) + '°C');
            }
            if (d.domain === 'media_player') return d.playing ? '播放中' : '待机';
            if (d.domain === 'sensor') return '只读';
            if (d.domain === 'keypad') return '场景面板';
            if (d.domain === 'voice') return '语音终端';
            // v2.3.9：新接入类型的状态文案（此前一律落到 type_label，卡片看不出开没开）
            if (d.domain === 'cover') {
                if (d.moving) return '动作中';
                return d.on ? '已打开' : '已关闭';
            }
            if (d.domain === 'switch') return d.on ? '已开' : '已关';
            if (d.domain === 'fan') {
                if (!d.on) return '已关';
                var pct = (d.percentage === null || d.percentage === undefined) ? -1 : Number(d.percentage);
                return pct >= 0 ? ('运行中 · ' + Math.round(pct) + '%') : '运行中';
            }
            if (d.domain === 'input_boolean') return d.on ? '开' : '关';
            if (d.domain === 'lock') {
                if (d.lock_state === 'jammed') return '卡住';
                return d.locked ? '已上锁' : '未上锁';
            }
            if (d.domain === 'button') return '按一下执行';
            if (d.domain === 'binary_sensor') return d.value || (d.on ? '触发' : '正常');
            if (d.domain === 'alarm') {
                return (d.value || '未知') + (d.triggered === true ? ' · 报警中' : '');
            }
            if (d.domain === 'other') {
                return (d.kind_label || '只读') + (d.value ? (' · ' + d.value) : '');
            }
            return d.type_label || '设备';
        }

        /** v2.3.9：设备上"顺带"的读数（插座功率、门磁电量…），加载项已归一好。 */
        function haReadingsHtml(d) {
            var list = Array.isArray(d.readings) ? d.readings : [];
            if (!list.length) return '';
            var chips = list.map(function (r) {
                return '<span class="ha-reading">' + escapeHtml(String(r.label || '')) +
                    ' ' + escapeHtml(String(r.value == null ? '—' : r.value)) +
                    escapeHtml(String(r.unit || '')) + '</span>';
            }).join('');
            return '<div class="ha-readings">' + chips + '</div>';
        }

        function haClimateDial(d) {
            var min = Number(d.min_temp);
            var max = Number(d.max_temp);
            if (!isFinite(min)) min = 16;
            if (!isFinite(max) || max <= min) max = 30;
            var target = Number(d.target);
            if (!isFinite(target)) target = min;
            var frac = Math.max(0, Math.min(1, (target - min) / (max - min)));
            var radius = 66;
            var circumference = 2 * Math.PI * radius;
            var progress = (circumference * frac).toFixed(1);
            var current = (d.current === null || d.current === undefined)
                ? '—' : Number(d.current).toFixed(1);
            return '<div class="thermo-dial">' +
                '<svg viewBox="0 0 180 180" aria-hidden="true">' +
                    '<circle class="thermo-ticks" cx="90" cy="90" r="77"></circle>' +
                    '<circle class="thermo-ring-bg" cx="90" cy="90" r="66"></circle>' +
                    '<circle class="thermo-ring-progress" cx="90" cy="90" r="66" stroke-dasharray="' +
                        progress + ' ' + circumference.toFixed(1) + '"></circle>' +
                '</svg>' +
                '<div class="thermo-copy">' +
                    '<span class="thermo-label">目标温度</span>' +
                '<span class="thermo-value">' + escapeHtml(haNumberText(d.target)) +
                    '<span class="degree">°</span></span>' +
                    '<span class="thermo-current">室温 ' + escapeHtml(current) + '°C' +
                        (d.humidity !== null && d.humidity !== undefined
                            ? ' · 湿度 ' + escapeHtml(String(d.humidity)) + '%' : '') + '</span>' +
                '</div>' +
            '</div>';
        }

        // v2.3.4：媒体卡从"一行标题 + 假装 42% 的进度条"补成真正能用的播放器。
        // 之前那条 42% 是写死的、与设备无关，用户看到的进度永远是同一格。
        function haClock(sec) {
            var n = Math.max(0, Math.floor(Number(sec) || 0));
            var m = Math.floor(n / 60);
            var s = n % 60;
            if (m >= 60) {
                var h = Math.floor(m / 60);
                return h + ':' + String(m % 60).padStart(2, '0') + ':' + String(s).padStart(2, '0');
            }
            return m + ':' + String(s).padStart(2, '0');
        }

        function haClimateBody(d) {
            var modes = (d.hvac_modes || []).filter(function (mode) { return mode !== 'off'; });
            if (!modes.length) modes = ['cool', 'heat', 'fan_only', 'auto'];
            if (d.mode && d.mode !== 'off' && modes.indexOf(d.mode) < 0) modes.push(d.mode);
            var canStep = d.online && d.target !== null && d.target !== undefined
                && isFinite(Number(d.target));
            var modeButtons = modes.map(function (mode) {
                return '<button class="bento-chip' + (d.mode === mode ? ' active' : '') +
                    '" type="button" aria-pressed="' + (d.mode === mode) +
                    '" data-ha-mode="' + escapeHtml(mode) + '"' + (d.online ? '' : ' disabled') +
                    '>' + escapeHtml(haModeLabel(mode)) + '</button>';
            }).join('');
            var fanModes = (d.fan_modes || []).slice();
            if (d.fan && fanModes.indexOf(d.fan) < 0) fanModes.push(d.fan);
            var fanOptions = fanModes.map(function (mode) {
                return '<option value="' + escapeHtml(mode) + '"' + (d.fan === mode ? ' selected' : '') +
                    '>' + escapeHtml(haFanLabel(mode)) + '</option>';
            }).join('');
            return '<div class="bento-body climate-body">' +
                '<div class="thermo-wrap">' +
                    '<button class="thermo-step" type="button" data-ha-temp-step="-0.5" aria-label="降低目标温度"' +
                        (canStep ? '' : ' disabled') + '>−</button>' +
                    haClimateDial(d) +
                    '<button class="thermo-step" type="button" data-ha-temp-step="0.5" aria-label="提高目标温度"' +
                        (canStep ? '' : ' disabled') + '>+</button>' +
                '</div>' +
                '<div class="climate-side">' +
                    '<span class="bento-label">模式</span>' +
                    '<div class="mode-grid">' + modeButtons + '</div>' +
                    '<span class="bento-label">风速</span>' +
                    (fanModes.length
                        ? '<select class="bento-select ha-select" data-ha-fan="1" aria-label="' +
                            escapeHtml(d.name + '风速') + '"' + (d.online ? '' : ' disabled') + '>' +
                            fanOptions + '</select>'
                        : '<div class="bento-select"><span>' + escapeHtml(d.fan || '—') + '</span></div>') +
                '</div>' +
            '</div>';
        }

        /** v2.5.2（W1）：卡片根的搜索串（名称 + 类型 + 实体 id）。
         *  room 搜索此前只读 `.dev-name-text` / `.device-sn`；v2.4.5 的新卡型改用
         *  sc-name / ha-tile-name / hmr-name（且 media/sensor 没有 .device-sn），
         *  于是灯/窗帘/风扇只能按"类型字"搜，媒体与传感器输入任何字都被隐藏。
         *  统一把搜索串挂在根上（escapeHtml），syncRoomUI 优先读它、旧卡回退。 */
        function haSearchText(d) {
            if (!d) return '';
            return [d.name, d.type_label || d.domain, d.entity_id].filter(function (x) {
                return x !== null && x !== undefined && x !== '';
            }).join(' ');
        }

        /** v2.4.6：传感器读数是"房间环境"，应当出现在该房间的**顶部**，
         *  而不是堆在页尾折叠组里（用户点报）。做成横排 chip，仍是 .device-item
         *  以便房间筛选（按 data-room 设 hidden）继续生效，点开照旧进详情。 */
        function haSensorChip(d) {
            var online = !!d.online;
            var val = (d.value == null || d.value === '') ? '—' : String(d.value);
            var unit = d.unit == null ? '' : String(d.unit);
            var name = d.name || d.type_label || '传感器';
            var a11yRoom = typeof d.room === 'string' ? d.room.trim() : '';
            // 2026-12-28 审计 P3：卡片可点/可聚焦却无名称。用 role="group"
            // 给整张卡一个可读名称，同时保留内部控件的独立无障碍语义
            // （不可用 button 角色包住按钮，否则读屏会吞掉内部按钮）。
            var a11yLabel = name + ' ' + val + unit
                + (a11yRoom ? '，' + a11yRoom : '')
                + (online ? '' : '，不可用') + '，按回车或空格打开详情';
            return '<article class="device-item ha-device ha-sensor-chip' +
                (online ? '' : ' is-unavailable') + '"' +
                ' data-room="' + escapeHtml((d.room || '').trim()) + '"' +
                ' data-ha-type="sensor"' +
                ' data-ha-entity="' + escapeHtml(String(d.entity_id || '')) + '"' +
                ' data-ha-on="0"' +
                ' data-ha-search="' + escapeHtml(haSearchText(d)) + '"' +
                ' role="group" aria-label="' + escapeHtml(a11yLabel) + '"' +
                ' tabindex="0">' +
                '<span class="dev-dot ' + (online ? 'dot-online' : 'dot-offline') + '"></span>' +
                '<span class="sc-name">' + escapeHtml(name) + '</span>' +
                '<span class="sc-val">' + escapeHtml(val) +
                    (unit ? '<i>' + escapeHtml(unit) + '</i>' : '') + '</span>' +
            '</article>';
        }

        /** v2.4.5：灯 / 窗帘 / 风扇的方格卡——点整张卡开详情，右上角是开关。
         *  只换外观，动作仍走既有的 data-ha-power / data-ha-cmd 属性。 */
        function haTileCard(d) {
            var domain = d.domain || 'unknown';
            var online = !!d.online;
            var room = typeof d.room === 'string' ? d.room.trim() : '';
            // 无位置能力的窗帘（后端固定下发 on=true、position=None）：
            // Number(null)===0，旧判只读 position 会把开着说成"已关"。
            // cover 的开合以 d.on === true 为准，位置只作为有值时的补充证据；
            // 位置缺失/非法时进度条落 0，但文案不得拼出"已开 0%"。
            var coverPosEmpty = domain === 'cover'
                && (d.position === null || d.position === undefined
                    || (typeof d.position === 'string' && d.position.trim() === ''));
            var raw = coverPosEmpty ? NaN
                : (domain === 'cover' ? Number(d.position)
                    : Number(d.level != null ? d.level : d.percentage));
            var hasRaw = isFinite(raw);
            var level = Math.max(0, Math.min(100, hasRaw ? raw : 0));
            var on;
            if (domain === 'light' || domain === 'fan') on = !!d.on;
            // 离线 cover 的 d.on 会被后端钉成 false，position 又可能保留最后
            // 一次上报值；不能拿它继续宣称"已开 x%"或"已关"。
            else if (domain === 'cover') on = online && (d.on === true || (hasRaw && raw > 0));
            else on = online && Number(d.position) > 0;
            var barPct = online ? level : 0;
            var attrs = ' data-room="' + escapeHtml(room) + '"' +
                ' data-ha-type="' + escapeHtml(domain) + '"' +
                ' data-ha-entity="' + escapeHtml(String(d.entity_id || '')) + '"' +
                ' data-ha-on="' + (on ? '1' : '0') + '"' +
                ' data-ha-search="' + escapeHtml(haSearchText(d)) + '"' +
                ' tabindex="0"';
            var toggle = domain === 'light'
                ? '<button class="ha-tile-power" type="button" aria-pressed="' + on + '"' +
                  ' aria-label="' + (on ? '关闭' : '打开') + escapeHtml(d.name || '') + '"' +
                  ' data-ha-power="1"' + (online ? '' : ' disabled') + '>' + HA_POWER_SVG + '</button>'
                : '<button class="ha-tile-power" type="button" aria-label="开合' + escapeHtml(d.name || '') + '"' +
                  ' data-ha-cmd="toggle"' + (online ? '' : ' disabled') + '>' + HA_TOGGLE_SVG + '</button>';
            var stateText;
            if (!online) {
                stateText = '不可用';
            } else if (domain === 'cover') {
                stateText = on ? ('已开' + (hasRaw ? ' ' + Math.round(level) + '%' : '')) : '已关';
            }
            else stateText = on ? (level > 0 ? '已开 ' + Math.round(level) + '%' : '已开') : '已关';
            // 2026-12-28 审计 P3：整卡可点/可聚焦，补分组语义与名称；内部
            // 电源按钮仍保持独立的按钮语义（role="group" 不吞子控件）。
            var a11yLabel = (d.name || '未命名设备') + '，' + stateText
                + (room ? '，' + room : '') + '，按回车或空格打开详情';
            return '<article class="device-item ha-device bento-card ha-tile' +
                (on ? ' is-on' : '') + (online ? '' : ' is-unavailable') + '"' + attrs +
                ' role="group" aria-label="' + escapeHtml(a11yLabel) + '">' +
                '<span class="dev-dot ' + (online ? 'dot-online' : 'dot-offline') + '"></span>' +
                toggle +
                '<span class="ha-tile-icon">' + haIconSvg(domain) + '</span>' +
                '<span class="ha-tile-name">' + escapeHtml(d.name || '未命名设备') + '</span>' +
                '<span class="ha-tile-state">' + escapeHtml(stateText) + '</span>' +
                '<span class="ha-tile-bar"><i style="width:' + barPct + '%"></i></span>' +
                '<span class="device-sn sr-only">HA · ' + escapeHtml(d.type_label || domain) + '</span>' +
            '</article>';
        }

        /** v2.4.5：媒体单行条（方案 A）——名称、曲名、进度、控制、音量全在同一行。 */
        function haMediaRow(d) {
            var online = !!d.online;
            var playing = !!d.playing;
            var dur = Number(d.duration) || 0;
            var pos = Number(d.position) || 0;
            var pct = dur > 0 ? Math.max(0, Math.min(100, (pos / dur) * 100)) : 0;
            var vol = typeof d.volume === 'number'
                ? Math.max(0, Math.min(100, Math.round(d.volume))) : null;
            var dis = online ? '' : ' disabled';
            var attrs = ' data-room="' + escapeHtml((d.room || '').trim()) + '"' +
                ' data-ha-type="media_player"' +
                ' data-ha-entity="' + escapeHtml(String(d.entity_id || '')) + '"' +
                ' data-ha-on="' + (playing ? '1' : '0') + '"' +
                ' data-ha-muted="' + (d.muted ? '1' : '0') + '"' +
                ' data-ha-shuffle-on="' + (d.shuffle ? '1' : '0') + '"' +
                ' data-ha-repeat-mode="' + escapeHtml(String(d.repeat || 'off')) + '"' +
                ' data-ha-search="' + escapeHtml(haSearchText(d)) + '"' +
                ' tabindex="0"';
            var track = d.track || '待机';
            var artist = d.artist || '';
            var a11yRoom = typeof d.room === 'string' ? d.room.trim() : '';
            // 2026-12-28 审计 P3：可点卡片补分组名称；播放/音量等内部按钮与
            // 滑杆的无障碍语义保持独立。
            var a11yLabel = (d.name || '媒体') + '，' + track
                + (artist ? '，' + artist : '')
                + (online ? ((playing ? '，播放中' : '，待机')
                    + (d.muted ? '，已静音' : '')) : '，不可用')
                + (a11yRoom ? '，' + a11yRoom : '') + '，按回车或空格打开详情';
            return '<article class="device-item ha-device bento-card ha-media-row' +
                (playing ? ' is-on' : '') + (online ? '' : ' is-unavailable') + '"' + attrs +
                ' role="group" aria-label="' + escapeHtml(a11yLabel) + '">' +
                '<span class="dev-dot ' + (online ? 'dot-online' : 'dot-offline') + '"></span>' +
                '<span class="hmr-ico">' + haIconSvg('media_player') + '</span>' +
                // v2.4.6：名称与曲名**上下两行**（左信息块），把进度条塞进中间空白，
                // 控制键与音量靠右——单行平铺时右半边会空一大片。
                '<span class="hmr-info">' +
                    '<span class="hmr-name">' + escapeHtml(d.name || '媒体') + '</span>' +
                    '<span class="hmr-track">' +
                        (d.muted ? '<i class="hmr-mute-tag">已静音</i>' : '') +
                        escapeHtml(track) +
                        (artist ? '<i> · ' + escapeHtml(artist) + '</i>' : '') + '</span>' +
                '</span>' +
                (dur > 0
                    ? '<span class="hmr-mid">' +
                        '<span class="hmr-bar"><i style="width:' + pct.toFixed(1) + '%"></i><em style="left:' +
                            pct.toFixed(1) + '%"></em></span>' +
                        '<span class="hmr-time">' + escapeHtml(haClock(pos)) + ' / ' +
                            escapeHtml(haClock(dur)) + '</span>' +
                      '</span>'
                    : '') +
                '<span class="hmr-ctl">' +
                    '<button class="hmr-btn" type="button" aria-label="上一曲" data-ha-media-prev="1"' +
                        (online && d.can_prev !== false ? '' : ' disabled') + '>' +
                        HA_PREV_SVG + '</button>' +
                    '<button class="hmr-btn hmr-play" type="button" aria-label="' +
                        (playing ? '暂停' : '播放') + '" data-ha-media="1"' + dis + '>' +
                        (playing ? HA_PAUSE_SVG : HA_PLAY_SVG) + '</button>' +
                    '<button class="hmr-btn" type="button" aria-label="下一曲" data-ha-media-next="1"' +
                        (online && d.can_next !== false ? '' : ' disabled') + '>' +
                        HA_NEXT_SVG + '</button>' +
                '</span>' +
                (vol !== null
                    ? '<span class="hmr-vol"><button class="hmr-btn" type="button" aria-label="' +
                        (d.muted ? '取消静音' : '静音') + '" data-ha-media-mute="1"' +
                        (online && d.can_mute !== false ? '' : ' disabled') + '>' +
                        (d.muted ? HA_MUTE_SVG : HA_VOL_SVG) + '</button>' +
                        '<input class="bento-slider hmr-slider" type="range" min="0" max="100" step="1" value="' +
                            vol + '" style="--val:' + vol + '%" data-ha-volume="1" aria-label="音量"' + dis + '>' +
                        '<span class="media-vol-num">' + vol + '</span></span>'
                    : '') +
            '</article>';
        }

        function haDeviceCard(d) {
            var domain = d.domain || 'unknown';
            // v2.4.6：方格卡与单行媒体条恢复启用。
            // 2.4.5 的「整页点不动」根因不在事件链路，而在 CSS：媒体条把在线绿点
            // 写成 position:static，`.dot-online::after`（absolute; inset:0 的涟漪）
            // 于是锚到整张卡、铺满并把所有点击吃掉。已改回 position:relative，
            // 并用 elementFromPoint 命中测试自证点击落到按钮上。
            if (domain === 'sensor') return haSensorChip(d);
            if (domain === 'light' || domain === 'cover' || domain === 'fan') return haTileCard(d);
            if (domain === 'media_player') return haMediaRow(d);
            // 到此只剩 climate / switch / fan 以外的已接入域：light/cover/fan/sensor/media
            // 已在上面提前 return，旧分支（v2.4.5 之前的卡型实现）已删除。
            var typeClass = domain;
            var layout = domain === 'climate' ? ' bento-climate' : '';
            // v2.3.9：新类型也要有"亮起态"，否则开关/窗帘/门锁卡片永远灰着。
            var on = false;
            if (domain === 'climate' || domain === 'switch' ||
                domain === 'input_boolean' || domain === 'binary_sensor') {
                on = !!d.on;
            } else if (domain === 'lock') {
                on = !!d.locked;
            } else if (domain === 'alarm') {
                on = d.triggered === true;
            }
            var online = !!d.online;
            var room = typeof d.room === 'string' ? d.room.trim() : '';
            var roomChip = '<span class="room-chip' + (room ? '' : ' unassigned') + '">' +
                escapeHtml(room || '未分配') + '</span>';
            var action = '';
            if (domain === 'climate') {
                action = '<button class="bento-power" type="button" aria-pressed="' + on +
                    '" aria-label="' + (on ? '关闭' : '打开') + escapeHtml(d.name) +
                    '" data-ha-power="1"' + (online ? '' : ' disabled') + '>' + HA_POWER_SVG + '</button>';
            } else if (domain === 'switch' || domain === 'input_boolean') {
                // v2.3.9：开关/风扇/虚拟开关走 homeassistant.toggle（跨域通用），
                // 别再套 light.turn_on——那对 switch 实体必然失败。
                action = '<button class="bento-power" type="button" aria-pressed="' + on +
                    '" aria-label="' + (on ? '关闭' : '打开') + escapeHtml(d.name) +
                    '" data-ha-cmd="toggle"' + (online ? '' : ' disabled') + '>' + HA_POWER_SVG + '</button>';
            } else if (domain === 'lock') {
                action = '<button class="bento-round" type="button" aria-label="' +
                    (d.locked ? '开锁' : '上锁') + escapeHtml(d.name) + '" data-ha-cmd="' +
                    (d.locked ? 'unlock' : 'lock') + '"' + (online ? '' : ' disabled') + '>' +
                    HA_LOCK_SVG + '</button>';
            } else if (domain === 'button') {
                action = '<button class="bento-round" type="button" aria-label="触发' +
                    escapeHtml(d.name) + '" data-ha-cmd="press"' + (online ? '' : ' disabled') + '>' +
                    HA_PLAY_SVG + '</button>';
            }
            var body = '';
            if (domain === 'climate') {
                body = haClimateBody(d);
            } else if (domain === 'keypad') {
                // v2.5.2（W8）：Web 端没有可用的 keypad 动作（后端只下发序号标签，
                // ha_bridge 也没有 event 动作目录）。此前画成可点的 <button>，点下去
                // 被卡片打开逻辑的 button 白名单/动作选择器双双忽略，永远没反应。
                // 改为只读标签：不再伪装成控件，待有真实动作映射再接回。
                var keys = (d.buttons || []).map(function (label) {
                    return '<span class="keypad-key">' + escapeHtml(label) + '</span>';
                }).join('');
                body = '<div class="bento-body keypad-body">' + keys + '</div>';
            } else if (domain === 'voice') {
                body = '<div class="bento-body"><div class="bento-value" style="font-size:22px;letter-spacing:-.03em">' +
                    (online ? '在线' : '离线') + '</div></div>';
            } else if (domain === 'switch' || domain === 'input_boolean') {
                body = '<div class="bento-body">' +
                    '<div class="bento-value">' + (d.on ? '已开' : '已关') + '</div>' +
                    haReadingsHtml(d) +
                '</div>';
            } else if (domain === 'lock') {
                body = '<div class="bento-body lock-body">' +
                    '<div class="lock-state">' + (d.locked ? '已上锁'
                        : (d.lock_state === 'jammed' ? '卡住' : '未上锁')) +
                        '<small>' + escapeHtml(String(d.lock_state || '')) + '</small>' +
                    '</div>' +
                    haReadingsHtml(d) +
                '</div>';
            } else if (domain === 'binary_sensor') {
                body = '<div class="bento-body"><div class="sensor-reading">' +
                    '<div class="bento-value" style="font-size:22px;letter-spacing:-.02em">' +
                        escapeHtml(String(d.value == null ? '—' : d.value)) + '</div>' +
                    '<div class="sensor-sub">' + escapeHtml(d.kind_label || '感应器') + '</div>' +
                '</div>' + haReadingsHtml(d) + '</div>';
            } else if (domain === 'button') {
                body = '<div class="bento-body"><div class="sensor-reading">' +
                    '<div class="sensor-sub">按一下执行（无状态）</div>' +
                '</div></div>';
            } else if (domain === 'other') {
                // 兜底只读卡：加湿器/扫地机/热水器这类至少"看得见 + 说人话"
                body = '<div class="bento-body"><div class="sensor-reading">' +
                    '<div class="bento-value">' + escapeHtml(String(d.value == null ? '—' : d.value)) +
                        (d.unit ? '<span class="unit">' + escapeHtml(String(d.unit)) + '</span>' : '') +
                    '</div>' +
                    '<div class="sensor-sub">' + escapeHtml(d.kind_label || '只读') + '</div>' +
                '</div>' + haReadingsHtml(d) + '</div>';
            } else if (domain === 'alarm') {
                // v2.4.0：安防面板只读，报警中整卡转警示色（is-on）
                body = '<div class="bento-body"><div class="sensor-reading">' +
                    '<div class="bento-value" style="font-size:22px;letter-spacing:-.02em">' +
                        escapeHtml(String(d.value == null ? '—' : d.value)) + '</div>' +
                    '<div class="sensor-sub">' +
                        (d.triggered === true ? '正在报警' : '只读 · 在 HA 里操作') + '</div>' +
                '</div></div>';
            }
            var attrs = ' data-room="' + escapeHtml(room) + '"' +
                ' data-ha-type="' + escapeHtml(domain) + '"' +
                ' data-ha-entity="' + escapeHtml(String(d.entity_id || '')) + '"' +
                ' data-ha-on="' + (on ? '1' : '0') + '"' +
                ' data-ha-target="' + (d.target === null || d.target === undefined ? '' : escapeHtml(String(d.target))) + '"' +
                ' data-ha-min="' + escapeHtml(String(d.min_temp == null ? '' : d.min_temp)) + '"' +
                ' data-ha-max="' + escapeHtml(String(d.max_temp == null ? '' : d.max_temp)) + '"' +
                ' data-ha-muted="' + (d.muted ? '1' : '0') + '"' +
                ' data-ha-shuffle-on="' + (d.shuffle ? '1' : '0') + '"' +
                ' data-ha-repeat-mode="' + escapeHtml(String(d.repeat || 'off')) + '"' +
                ' data-ha-search="' + escapeHtml(haSearchText(d)) + '"' +
                ' tabindex="0"' +
                ' data-devstate="' + (online ? 'open' : 'offline') + '"';
            // 2026-12-28 审计 P3：整卡可点/可聚焦但无名。role="group" +
            // aria-label 提供名称与分组语义，内部按钮继续独立可读。
            var a11yLabel = (d.name || '未命名设备')
                + (room ? '，' + room : '')
                + '，HA ' + (d.type_label || domain)
                + (online ? '' : '，不可用') + '，按回车或空格打开详情';
            return '<article class="device-item ha-device bento-card bento-' + typeClass + layout +
                (on ? ' is-on' : '') + (online ? '' : ' is-unavailable') + '"' + attrs +
                ' role="group" aria-label="' + escapeHtml(a11yLabel) + '">' +
                '<div class="bento-head">' +
                    '<span class="dev-dot ' + (online ? 'dot-online' : 'dot-offline') + '"></span>' +
                    '<span class="bento-icon">' + haIconSvg(domain) + '</span>' +
                    '<div class="bento-title">' +
                        '<span class="bento-name"><span class="dev-name-text">' + escapeHtml(d.name || '未命名设备') + '</span></span>' +
                        '<span class="bento-sub">' + roomChip + ' · ' + escapeHtml(haSubText(d)) + '</span>' +
                    '</div>' +
                    action +
                '</div>' +
                '<span class="device-sn sr-only">HA · ' + escapeHtml(d.type_label || domain) + '</span>' +
                body +
            '</article>';
        }

        function haSceneCard(s) {
            var primary = s.kind === 'scene';
            // v2.4.0：脚本也是可执行卡片，文案要与"快捷按钮"区分开
            var action = primary ? '一键执行' : (s.kind === 'script' ? '运行脚本' : '快捷按钮');
            var roomText = s.room || '全屋';
            var meta = action + ' · ' + roomText;
            return '<button class="scene-card' + (primary ? ' scene-card-primary' : ' scene-card-quick') +
                '" type="button" data-ha-scene-id="' + escapeHtml(s.id) +
                '" data-ha-scene-kind="' + escapeHtml(s.kind || 'scene') +
                '" data-room="' + escapeHtml(s.room || '') +
                '" aria-label="' + escapeHtml((s.name || '场景') + '，' + meta) + '">' +
                '<span class="scene-card-icon">' + (primary ? haIconSvg('scene') : HA_POWER_SVG) + '</span>' +
                '<span class="scene-card-copy">' +
                    '<span class="scene-card-name">' + escapeHtml(s.name || '未命名场景') + '</span>' +
                    '<span class="scene-card-meta">' +
                        '<span class="scene-meta-action">' + escapeHtml(action) + '</span>' +
                        '<span class="scene-meta-sep"> · </span>' +
                        '<span class="scene-meta-room">' + escapeHtml(roomText) + '</span>' +
                    '</span>' +
                '</span>' +
                '<span class="scene-card-go" aria-hidden="true">▶</span>' +
            '</button>';
        }

        function renderHaScenes() {
            var bar = document.getElementById('sceneBar');
            var row = document.getElementById('sceneRow');
            var count = document.getElementById('sceneCount');
            if (!bar || !row) return;
            if (count) count.textContent = HA_STATE.scenes.length;
            row.innerHTML = HA_STATE.scenes.map(haSceneCard).join('');
            bar.hidden = HA_STATE.scenes.length === 0;
        }

        // v2.4.5：按类型分组（组序与小程序 GROUP_DEFS 对齐，两端一套顺序）。
        // 只把现有卡片**包进** <section>，卡片内部一行不动——先把"同一类型放一起"
        // 这一层落地；方格/单行媒体条属于下一层的卡型改造。
        var HA_GROUP_ORDER = [
            ['cover', '窗帘'], ['light', '灯'], ['climate', '空调'],
            ['switch', '开关插座'], ['fan', '风扇'], ['media_player', '媒体'],
            ['lock', '门锁'], ['alarm', '安防'], ['sensor', '传感器'],
            ['binary_sensor', '感应器'], ['button', '按钮'], ['input_boolean', '快捷开关']
        ];

        function haGroupOf(domain) {
            for (var i = 0; i < HA_GROUP_ORDER.length; i++) {
                if (HA_GROUP_ORDER[i][0] === domain) return HA_GROUP_ORDER[i];
            }
            return null;
        }

        function renderHaDevices() {
            var grid = document.getElementById('haDeviceGrid');
            if (!grid) return;
            var buckets = {};
            var others = [];
            HA_STATE.devices.forEach(function (d) {
                var g = haGroupOf(d.domain || 'unknown');
                if (!g) { others.push(d); return; }
                (buckets[g[0]] = buckets[g[0]] || []).push(d);
            });
            var html = '';
            // v2.4.6：传感器（环境读数）置顶成横排 chip——它描述的是"这个房间的
            // 环境"，应出现在房间内容上方；此前被塞成页尾折叠组（用户点报）。
            var sensors = buckets.sensor || [];
            if (sensors.length) {
                html += '<section class="ha-group ha-group-sensors" data-group="sensor">' +
                    '<div class="ha-group-head">' +
                        '<span class="ha-group-name">环境</span>' +
                        '<span class="ha-group-count">' + sensors.length + '</span>' +
                    '</div>' +
                    '<div class="ha-sensor-strip">' + sensors.map(haSensorChip).join('') + '</div>' +
                '</section>';
            }
            HA_GROUP_ORDER.forEach(function (pair) {
                if (pair[0] === 'sensor') return;   // 已置顶，循环里跳过
                var items = buckets[pair[0]];
                if (!items || !items.length) return;
                html += '<section class="ha-group" data-group="' + pair[0] + '">' +
                    '<div class="ha-group-head">' +
                        '<span class="ha-group-name">' + escapeHtml(pair[1]) + '</span>' +
                        '<span class="ha-group-count">' + items.length + '</span>' +
                    '</div>' +
                    '<div class="ha-group-body">' + items.map(haDeviceCard).join('') + '</div>' +
                '</section>';
            });
            if (others.length) {
                html += '<section class="ha-group" data-group="other">' +
                    '<div class="ha-group-head">' +
                        '<span class="ha-group-name">其他</span>' +
                        '<span class="ha-group-count">' + others.length + '</span>' +
                    '</div>' +
                    '<div class="ha-group-body">' + others.map(haDeviceCard).join('') + '</div>' +
                '</section>';
            }
            grid.innerHTML = html;
            grid.hidden = HA_STATE.devices.length === 0;
            // 面板是 body 级单例，卡片整片重绘不会带走它；这里把新数据灌回去，
            // 否则开着面板时开/关灯，面板里的状态会一直停在打开那一刻。
            if (_haDetailId) refreshHaDetail();
        }

        /** v2.5.3（W10）：卡片稳定键。后端每个 kind 都下发 entity_id（多实体设备
         *  由后端按实体拆卡），它在卡片集合里唯一，与卡片根 data-ha-entity 同源。 */
        function haCardKey(d) {
            return String((d && d.entity_id) || '');
        }

        /** v2.5.3（W10）：设备网格的**布局**签名（分组 + 组内顺序）。
         *  只有它变化（设备增删、换组、组内顺序变）才允许整片重建 #haDeviceGrid；
         *  纯状态变化，乃至名称/房间/能力位变化，都走单卡替换（见 _haReplaceChangedCards）。
         *  必须按 renderHaDevices 的视觉顺序拼：sensors 置顶 → HA_GROUP_ORDER → other。 */
        function haDevicesLayoutSig(devices) {
            var buckets = {};
            var others = [];
            (devices || []).forEach(function (d) {
                var g = haGroupOf((d && d.domain) || 'unknown');
                if (!g) { others.push(d); return; }
                (buckets[g[0]] = buckets[g[0]] || []).push(d);
            });
            var parts = [];
            var sensors = buckets.sensor || [];
            if (sensors.length) parts.push('sensor:' + sensors.map(haCardKey).join(','));
            HA_GROUP_ORDER.forEach(function (pair) {
                if (pair[0] === 'sensor') return;
                var items = buckets[pair[0]];
                if (items && items.length) parts.push(pair[0] + ':' + items.map(haCardKey).join(','));
            });
            if (others.length) parts.push('other:' + others.map(haCardKey).join(','));
            return parts.join('|');
        }

        function _haFindCardByEntity(root, entity) {
            if (!root || !entity) return null;
            var cards = root.querySelectorAll('.ha-device');
            for (var i = 0; i < cards.length; i++) {
                if ((cards[i].getAttribute('data-ha-entity') || '') === entity) return cards[i];
            }
            return null;
        }

        /** v2.5.3（W10）：焦点身份不存节点引用（重绘会换节点），存 data-ha-* 控件属性
         *  （含值：模式/预设/步进才有区分度）或 .sheet-close 标记。 */
        function _haFocusSig(el) {
            if (!el || !el.getAttribute) return null;
            if (el.classList && el.classList.contains('sheet-close')) return { close: true };
            var attrs = [];
            var list = el.attributes || [];
            for (var i = 0; i < list.length; i++) {
                var n = list[i].name;
                if (n.indexOf('data-ha-') === 0) attrs.push([n, list[i].value]);
            }
            if (!attrs.length) return null;
            // tag/class 只用于在多个控件共享同一 data-ha-* 组合时择优（详情里的
            // hero 与中部播放键都带 data-ha-media="1"）；匹配不到时仍回退属性匹配。
            return {
                attrs: attrs,
                tag: el.tagName || '',
                cls: (el.getAttribute && el.getAttribute('class')) || '',
            };
        }

        function _haApplyFocusSig(root, sig) {
            if (!root || !sig) return false;
            var target = null;
            if (sig.close) {
                target = root.querySelector('.sheet-close');
            } else if (sig.attrs && sig.attrs.length) {
                var nodes = root.querySelectorAll('*');
                var fallback = null;
                for (var i = 0; i < nodes.length && !target; i++) {
                    var ok = true;
                    for (var j = 0; j < sig.attrs.length; j++) {
                        if (nodes[i].getAttribute(sig.attrs[j][0]) !== sig.attrs[j][1]) { ok = false; break; }
                    }
                    if (!ok) continue;
                    if (!fallback) fallback = nodes[i];
                    if (!sig.tag || nodes[i].tagName !== sig.tag) continue;
                    if ((nodes[i].getAttribute('class') || '') === sig.cls) target = nodes[i];
                }
                if (!target) target = fallback;
            }
            if (target && target.focus) {
                try { target.focus({ preventScroll: true }); return true; } catch (e) { /* 老浏览器回退 */ }
                try { target.focus(); return true; } catch (e2) { /* 已不可聚焦 */ }
            }
            return false;
        }

        function _haCaptureGridFocus(grid) {
            var active = document.activeElement;
            if (!active || !grid || !grid.contains || !grid.contains(active)) return null;
            var card = active.closest ? active.closest('.ha-device') : null;
            if (!card || !grid.contains(card)) return null;
            var entity = card.getAttribute('data-ha-entity') || '';
            if (!entity) return null;
            return { entity: entity, self: active === card, sig: _haFocusSig(active) };
        }

        function _haRestoreGridFocus(grid, desc) {
            if (!desc || !grid) return;
            var card = _haFindCardByEntity(grid, desc.entity);
            if (!card) return;
            if (desc.self) {
                if (card.focus) { try { card.focus({ preventScroll: true }); } catch (e) { /* 无焦点回退 */ } }
                return;
            }
            if (!_haApplyFocusSig(card, desc.sig) && card.focus) {
                try { card.focus({ preventScroll: true }); } catch (e2) { /* 无焦点回退 */ }
            }
        }

        /** v2.5.3（W10）：纯状态变化时，只为 payload 真的变了的卡换节点（按
         *  data-ha-entity 粒度）。未变卡节点（含其 <img>/<button>）原样保留。
         *  返回 false = 内存映射与 DOM 不同步（找不到卡），调用方回退整片重建。 */
        function _haReplaceChangedCards(grid, devices) {
            var next = {};
            var ok = true;
            for (var i = 0; i < devices.length; i++) {
                var d = devices[i];
                var key = haCardKey(d);
                var state = JSON.stringify(d);
                next[key] = state;
                var prev = HA_STATE.cards ? HA_STATE.cards[key] : undefined;
                if (prev === state) continue;
                var old = _haFindCardByEntity(grid, key);
                if (!old) { ok = false; continue; }
                var holder = document.createElement('div');
                holder.innerHTML = haDeviceCard(d);
                var fresh = holder.firstElementChild;
                if (!fresh || !old.parentNode) { ok = false; continue; }
                old.parentNode.replaceChild(fresh, old);
            }
            if (ok) HA_STATE.cards = next;
            return ok;
        }

        async function _loadHaDevicesNow() {
            var grid = document.getElementById('haDeviceGrid');
            if (!grid) return false;
            var active = document.activeElement;
            if (active && grid.contains && grid.contains(active)) {
                var tag = String(active.tagName || '').toUpperCase();
                var sameAction = _haForceNextRefresh && active === _haForceTarget;
                if ((tag === 'INPUT' || tag === 'SELECT') && !sameAction) return true;
            }
            _haForceNextRefresh = false;
            _haForceTarget = null;
            try {
                var resp = await haApi('/window_controller_gateway/ha_overview');
                if (!resp.ok) {
                    HA_STATE.failed = true;
                    syncRoomUI();
                    return false;
                }
                var data = await resp.json();
                if (!data || typeof data !== 'object' || Array.isArray(data)) {
                    HA_STATE.failed = true;
                    syncRoomUI();
                    return false;
                }
                var devices = Array.isArray(data.devices) ? data.devices : [];
                var scenes = Array.isArray(data.scenes) ? data.scenes : [];
                var areas = Array.isArray(data.areas) ? data.areas.filter(function (x) {
                    return typeof x === 'string';
                }) : [];
                var sig = JSON.stringify({ devices: devices, scenes: scenes, areas: areas });
                // 请求在途期间焦点可能刚落进滑杆/下拉；此时不能换掉整片
                // DOM，否则正在拖动的控件会被销毁。焦点离开后由 focusout
                // 补一次刷新。
                var activeAfter = document.activeElement;
                if (activeAfter && grid.contains && grid.contains(activeAfter)) {
                    var tagAfter = String(activeAfter.tagName || '').toUpperCase();
                    if (tagAfter === 'INPUT' || tagAfter === 'SELECT') return true;
                }
                var wasFailed = HA_STATE.failed;
                HA_STATE.loaded = true;
                HA_STATE.failed = false;
                if (sig === HA_STATE.sig) {
                    // 失败→成功但数据没变（如上次成功为空目录）：仍要重画空态，
                    // 把"加载失败"改回"真的为空"。
                    if (wasFailed) syncRoomUI();
                    return true;
                }
                // v2.5.3（W10）：把"结构"与"状态"分开——
                //  · layoutSig（分组/顺序）变了 → 整片重建（含首次渲染）；
                //  · 否则只替换 payload 变了的卡（按 data-ha-entity），未变的卡节点原样保留；
                //  · 场景栏只在 scenes 数组变化时才整片重绘（纯设备状态变化不碰它）。
                // 这样轮询/动作后的刷新不再把整片 DOM 和其中的 <img>/焦点节点换掉。
                var layoutSig = haDevicesLayoutSig(devices);
                var sceneSig = JSON.stringify(scenes);
                var focusDesc = _haCaptureGridFocus(grid);
                HA_STATE.sig = sig;
                HA_STATE.devices = devices;
                HA_STATE.scenes = scenes;
                HA_STATE.areaOrder = areas;
                var rebuilt = false;
                if (layoutSig !== HA_STATE.layoutSig) {
                    HA_STATE.layoutSig = layoutSig;
                    HA_STATE.cards = {};
                    devices.forEach(function (d) {
                        HA_STATE.cards[haCardKey(d)] = JSON.stringify(d);
                    });
                    renderHaDevices();
                    rebuilt = true;
                } else if (!_haReplaceChangedCards(grid, devices)) {
                    // 内存账本与 DOM 不同步（极少见）→ 回退整片重建，绝不留下旧卡。
                    HA_STATE.cards = {};
                    devices.forEach(function (d) {
                        HA_STATE.cards[haCardKey(d)] = JSON.stringify(d);
                    });
                    renderHaDevices();
                    rebuilt = true;
                }
                grid.hidden = devices.length === 0;
                if (sceneSig !== HA_STATE.sceneSig) {
                    HA_STATE.sceneSig = sceneSig;
                    renderHaScenes();
                }
                // 被替换卡上的焦点按实体 + 控件属性找回；未变卡的焦点节点没被动过。
                _haRestoreGridFocus(grid, focusDesc);
                if (!rebuilt && _haDetailId) refreshHaDetail();
                syncRoomUI();
                return true;
            } catch (e) {
                // 保留上一轮 devices/scenes/areaOrder，只把本轮标成失败；
                // 冷加载（从未成功）时由 syncRoomUI 显示可重试的错误空态。
                HA_STATE.failed = true;
                syncRoomUI();
                return false;
            }
        }

        async function loadHaDevices() {
            if (_haRefreshInFlight) {
                var inFlight = _haRefreshInFlight;
                if (!_haForceNextRefresh) return inFlight;
                // 动作后的强制刷新撞上在途轮询：等旧请求收口后再补一轮，
                // 不要被合并逻辑吞掉。
                await inFlight.catch(function () {});
                if (_haRefreshInFlight === inFlight) _haRefreshInFlight = null;
                return loadHaDevices();
            }
            var p = _loadHaDevicesNow();
            _haRefreshInFlight = p;
            try { return await p; }
            finally { if (_haRefreshInFlight === p) _haRefreshInFlight = null; }
        }

        async function haCallService(domain, service, data) {
            var resp = await haApi('/services/' + domain + '/' + service, 'POST', data);
            if (!resp.ok) {
                throw new Error(await haErrDetail(resp));
            }
            return true;
        }

        // 失败后把受影响卡片的 payload 缓存作废：服务端真值未变时普通
        // 签名去重会早退，乐观属性就成了不能自愈的假状态。
        function _haInvalidateCachedEntity(entity) {
            if (!entity || typeof HA_STATE === 'undefined' || !HA_STATE) return;
            var devices = Array.isArray(HA_STATE.devices) ? HA_STATE.devices : [];
            for (var i = 0; i < devices.length; i++) {
                var d = devices[i] || {};
                if (d.entity_id !== entity && d.id !== entity) continue;
                if (HA_STATE.cards && typeof HA_STATE.cards === 'object') {
                    delete HA_STATE.cards[haCardKey(d)];
                }
            }
            HA_STATE.sig = '';
        }

        function haRunAction(button, task, okText) {
            if (button && button.disabled) return;
            if (button) button.disabled = true;
            Promise.resolve().then(task).then(function () {
                if (okText) showToast(okText, 'ok');
            }).catch(function (e) {
                // 静音/随机/循环/温度等在请求前已写乐观状态；失败必须让
                // 下一次刷新真正重绘受影响卡片，而不是被签名去重早退吞掉。
                try {
                    var scope = button && typeof haActionScope === 'function'
                        ? haActionScope(button) : null;
                    _haInvalidateCachedEntity(
                        scope && scope.getAttribute ? scope.getAttribute('data-ha-entity') : '');
                } catch (rollbackErr) { /* 保持原错误提示 */ }
                showToast('操作失败: ' + ((e && e.message) || e), 'err');
            }).finally(function () {
                if (button && button.isConnected) button.disabled = false;
                // 亮度滑杆/风速下拉在 change 后仍可能保持焦点；强制下一次重绘
                // 拿到服务端真值（否则 30s 轮询前会看起来“点了没变”）。
                _haForceNextRefresh = true;
                _haForceTarget = button;
                setTimeout(function () { loadHaDevices(); }, 900);
            });
        }

        function haHandleAction(event) {
            var target = event.target && event.target.closest ? event.target.closest(
                '[data-ha-power],[data-ha-mode],[data-ha-temp-step],[data-ha-preset-mode],[data-ha-media],' +
                '[data-ha-media-prev],[data-ha-media-next],[data-ha-media-mute],[data-ha-volume],' +
                '[data-ha-shuffle],[data-ha-repeat],[data-ha-temp],[data-ha-cmd],' +
                'button[data-ha-swing],button[data-ha-swing-h]') : null;
            if (!target) return;
            // v2.3.2：卡片与详情面板同一套动作解析。面板不在卡片里（body 级单例，
            // 见 ensureHaDetailSheet），所以上下文元素要按作用域取，不能只认 .ha-device。
            var card = haActionScope(target);
            if (!card) return;
            var entity = card.getAttribute('data-ha-entity') || '';
            if (!entity) return;
            // v2.5.1：详情面板是全局单例，状态位也挂在面板本身上；老代码里按钮的
            // closest() 会一路回溯到面板，把面板当成"随机播放按钮"（点空调摆风 →
            // 弹"随机播放已开"）。面板/卡片本体永远不是控件，只有其中的真实控件才算。
            // v2.5.2（W7）：状态位与控件位分名——按钮用 data-ha-shuffle /
            // data-ha-repeat（控件标记），实体状态用 data-ha-shuffle-on /
            // data-ha-repeat-mode（只挂在 card/panel，绝不能进 closest 选择器）。
            // 守卫保留：其他任何挂在作用域根上的状态属性都不该被当控件。
            if (target === card) return;
            if (target.hasAttribute('data-ha-power')) {
                var type = card.getAttribute('data-ha-type');
                var on = card.getAttribute('data-ha-on') === '1';
                // v2.3.6：media_player 没有统一的 turn_on/turn_off 语义，遇到它走播放暂停
                var powerDomain = type === 'climate' ? 'climate'
                    : (type === 'media_player' ? 'media_player' : 'light');
                haRunAction(target, function () {
                    if (powerDomain === 'media_player') {
                        return haCallService('media_player', 'media_play_pause', { entity_id: entity });
                    }
                    return haCallService(powerDomain, on ? 'turn_off' : 'turn_on', {
                        entity_id: entity
                    });
                }, powerDomain === 'media_player' ? '播放/暂停已发送' : (on ? '已关闭' : '已开启'));
                return;
            }
            // v2.3.9：窗帘/门锁/按钮/开关这一类"动作词"统一走这里。
            // 服务域从卡片的 data-ha-type 取，服务名只从这张固定表里选——
            // 与 ha_bridge 的白名单同口径，别在这里接受任意 service 字符串。
            if (target.hasAttribute('data-ha-cmd')) {
                var cmd = String(target.getAttribute('data-ha-cmd') || '');
                var cmdDomain = card.getAttribute('data-ha-type') || '';
                var cmdTable = {
                    toggle: { service: 'toggle', label: '已切换' },
                    open: { service: 'open_cover', label: '正在打开' },
                    close: { service: 'close_cover', label: '正在关闭' },
                    stop: { service: 'stop_cover', label: '已停止' },
                    lock: { service: 'lock', label: '已上锁' },
                    unlock: { service: 'unlock', label: '已开锁' },
                    press: { service: 'press', label: '已触发' }
                };
                var cmdSpec = cmdTable[cmd];
                if (!cmdSpec) return;
                var serviceDomain = 'homeassistant';
                if (cmd === 'open' || cmd === 'close' || cmd === 'stop' ||
                    (cmd === 'toggle' && cmdDomain === 'cover')) {
                    serviceDomain = 'cover';
                } else if (cmd === 'lock' || cmd === 'unlock') {
                    serviceDomain = 'lock';
                } else if (cmd === 'press') {
                    serviceDomain = cmdDomain === 'input_button' ? 'input_button' : 'button';
                }
                haRunAction(target, function () {
                    return haCallService(serviceDomain, cmdSpec.service, { entity_id: entity });
                }, cmdSpec.label);
                return;
            }
            if (target.hasAttribute('data-ha-media')) {
                // 2026-12-31：卡片上的音量/静音区自 v2.7.4 收起后，音箱处于
                // 静音时点「播放」只会看到"已发送"却没有任何声音（现场小米音箱
                // is_volume_muted=true）。未在播放却按了播放，先取消静音再起播；
                // 正在播放时该键仍是"暂停"，不会顺手改静音状态。
                var playUnmute = card.getAttribute('data-ha-muted') === '1' &&
                    card.getAttribute('data-ha-on') !== '1';
                haRunAction(target, function () {
                    if (playUnmute) {
                        card.setAttribute('data-ha-muted', '0');
                        return haCallService('media_player', 'volume_mute', {
                            entity_id: entity, is_volume_muted: false
                        }).then(function () {
                            return haCallService('media_player', 'media_play_pause', {
                                entity_id: entity
                            });
                        });
                    }
                    return haCallService('media_player', 'media_play_pause', {
                        entity_id: entity
                    });
                }, playUnmute ? '已取消静音并播放' : '播放/暂停已发送');
                return;
            }
            // v2.3.4：媒体卡补齐上一曲/下一曲/静音/音源/音量（此前只有播放暂停）。
            if (target.hasAttribute('data-ha-media-prev') || target.hasAttribute('data-ha-media-next')) {
                var stepService = target.hasAttribute('data-ha-media-prev')
                    ? 'media_previous_track' : 'media_next_track';
                haRunAction(target, function () {
                    return haCallService('media_player', stepService, { entity_id: entity });
                }, target.hasAttribute('data-ha-media-prev') ? '上一曲' : '下一曲');
                return;
            }
            if (target.hasAttribute('data-ha-media-mute')) {
                var nowMuted = card.getAttribute('data-ha-muted') === '1';
                card.setAttribute('data-ha-muted', nowMuted ? '0' : '1');
                // 设备不支持单独的取消静音时用 volume_set 兜底（有些集成只实现其一）。
                haRunAction(target, function () {
                    return haCallService('media_player', 'volume_mute', {
                        entity_id: entity, is_volume_muted: !nowMuted
                    }).catch(function (e) {
                        if (!nowMuted) throw e;
                        return haCallService('media_player', 'volume_set', {
                            entity_id: entity, volume_level: 0.2
                        });
                    });
                }, nowMuted ? '已取消静音' : '已静音');
                return;
            }
            // v2.3.6：随机 / 循环（能力位 can_shuffle / can_repeat 决定是否渲染）
            // v2.5.2：target 是按钮（data-ha-shuffle），当前状态从 card 的 *-on/*-mode 读。
            if (target.hasAttribute('data-ha-shuffle')) {
                var nowShuffle = card.getAttribute('data-ha-shuffle-on') === '1';
                card.setAttribute('data-ha-shuffle-on', nowShuffle ? '0' : '1');
                haRunAction(target, function () {
                    return haCallService('media_player', 'shuffle_set', {
                        entity_id: entity, shuffle: !nowShuffle
                    });
                }, nowShuffle ? '随机播放已关' : '随机播放已开');
                return;
            }
            if (target.hasAttribute('data-ha-repeat')) {
                var nowRepeat = card.getAttribute('data-ha-repeat-mode') || 'off';
                var repeatOrder = ['off', 'all', 'one'];
                var nextRepeat = repeatOrder[(repeatOrder.indexOf(nowRepeat) + 1) % repeatOrder.length];
                card.setAttribute('data-ha-repeat-mode', nextRepeat);
                haRunAction(target, function () {
                    return haCallService('media_player', 'repeat_set', {
                        entity_id: entity, repeat: nextRepeat
                    });
                }, '循环模式：' + _haRepeatLabel(nextRepeat));
                return;
            }
            if (target.hasAttribute('data-ha-volume')) {
                // 拖动过程只改本地数字，松手（change）才发服务——否则一次拖动就是几十次调用。
                return;
            }
            if (target.hasAttribute('data-ha-mode')) {
                var mode = target.getAttribute('data-ha-mode');
                haRunAction(target, function () {
                    return haCallService('climate', 'set_hvac_mode', {
                        entity_id: entity, hvac_mode: mode
                    });
                }, '模式已切换：' + haModeLabel(mode));
                return;
            }
            if (target.hasAttribute('data-ha-temp-step')) {
                var rawBase = card.getAttribute('data-ha-target');
                if (rawBase === null || String(rawBase).trim() === '') return;
                var base = Number(rawBase);
                var step = Number(target.getAttribute('data-ha-temp-step'));
                if (!isFinite(base) || !isFinite(step)) return;
                var lo = Number(card.getAttribute('data-ha-min'));
                var hi = Number(card.getAttribute('data-ha-max'));
                if (!isFinite(lo)) lo = 16;
                if (!isFinite(hi)) hi = 30;
                var next = Math.max(lo, Math.min(hi, Math.round((base + step) * 2) / 2));
                card.setAttribute('data-ha-target', String(next));
                haRunAction(target, function () {
                    return haCallService('climate', 'set_temperature', {
                        entity_id: entity, temperature: next
                    });
                }, '目标温度: ' + haNumberText(next) + '°C');
                return;
            }
            if (target.hasAttribute('data-ha-temp')) {
                // 回车提交 = 走 change 事件那一条（浏览器 number input 回车会触发 change）
                return;
            }
            if (target.hasAttribute('data-ha-preset-mode')) {
                var preset = target.getAttribute('data-ha-preset-mode');
                haRunAction(target, function () {
                    return haCallService('climate', 'set_preset_mode', {
                        entity_id: entity, preset_mode: preset
                    });
                }, '预设已设置：' + haPresetLabel(preset));
                return;
            }
            // v2.5.1：摆风芯片是 <button>，只有 click 会来；v2.4.3 把这两支放进了
            // haHandleChange（change 事件按钮永远不触发）→ 点了没反应。
            if (target.matches('button[data-ha-swing-h]')) {
                // 左右摆风单独一路服务（set_swing_horizontal_mode），
                // 不能并进上下摆风——两者是独立属性，并进去会互相覆盖。
                var swingH = target.getAttribute('data-ha-swing-h');
                haRunAction(target, function () {
                    return haCallService('climate', 'set_swing_horizontal_mode', {
                        entity_id: entity, swing_horizontal_mode: swingH
                    });
                }, '左右摆风：' + haSwingLabel(swingH));
                return;
            }
            if (target.matches('button[data-ha-swing]')) {
                var swingV = target.getAttribute('data-ha-swing');
                haRunAction(target, function () {
                    return haCallService('climate', 'set_swing_mode', {
                        entity_id: entity, swing_mode: swingV
                    });
                }, '上下摆风：' + haSwingLabel(swingV));
            }
        }

        function haHandleChange(event) {
            var target = event.target;
            if (!target || !target.matches) return;
            var card = haActionScope(target);
            if (!card) return;
            var entity = card.getAttribute('data-ha-entity') || '';
            if (!entity) return;
            if (target.matches('input[data-ha-light]')) {
                var level = Number(target.value);
                if (!isFinite(level)) return;
                haRunAction(target, function () {
                    return haCallService('light', 'turn_on', {
                        entity_id: entity, brightness_pct: level
                    });
                }, '亮度已设置');
            } else if (target.matches('input[data-ha-cover-pos]')) {
                // v2.4.0：窗帘开合度滑杆（此前 Web 详情只有开/合/停三颗钮）
                var coverPos = Number(target.value);
                if (!isFinite(coverPos)) return;
                coverPos = Math.max(0, Math.min(100, Math.round(coverPos)));
                haRunAction(target, function () {
                    return haCallService('cover', 'set_cover_position', {
                        entity_id: entity, position: coverPos
                    });
                }, '开合度已设为 ' + coverPos + '%');
            } else if (target.matches('input[data-ha-fan-pct]')) {
                var fanPct = Number(target.value);
                if (!isFinite(fanPct)) return;
                fanPct = Math.max(0, Math.min(100, Math.round(fanPct)));
                haRunAction(target, function () {
                    return haCallService('fan', 'set_percentage', {
                        entity_id: entity, percentage: fanPct
                    });
                }, '风速已设为 ' + fanPct + '%');
            } else if (target.matches('input[data-ha-temp]')) {
                // v2.3.6：空调目标温度可直接输入（此前只有 ± 步进）。
                var tRaw = Number(target.value);
                if (!isFinite(tRaw)) { target.value = card.getAttribute('data-ha-target') || ''; return; }
                var tLo = Number(card.getAttribute('data-ha-min'));
                var tHi = Number(card.getAttribute('data-ha-max'));
                if (!isFinite(tLo)) tLo = 16;
                if (!isFinite(tHi)) tHi = 30;
                var tStep = Number(card.getAttribute('data-ha-step'));
                if (!isFinite(tStep) || tStep <= 0) tStep = 0.5;
                var tNext = Math.max(tLo, Math.min(tHi, tRaw));
                tNext = Math.round((tNext - tLo) / tStep) * tStep + tLo;
                tNext = Math.round(tNext * 100) / 100;
                target.value = haNumberText(tNext);
                card.setAttribute('data-ha-target', String(tNext));
                haRunAction(target, function () {
                    return haCallService('climate', 'set_temperature', {
                        entity_id: entity, temperature: tNext
                    });
                }, '目标温度: ' + haNumberText(tNext) + '°C');
            } else if (target.matches('input[data-ha-volume]')) {
                // 松手才发（input 事件只更新本地数字）：一次拖动几十个 input 事件，
                // 每个都发一次服务＝把 HA 的服务队列打满。
                var vol = Math.max(0, Math.min(100, Math.round(Number(target.value))));
                if (!isFinite(vol)) return;
                haRunAction(target, function () {
                    return haCallService('media_player', 'volume_set', {
                        entity_id: entity, volume_level: vol / 100
                    });
                }, '音量 ' + vol + '%');
            } else if (target.matches('input[data-ha-seek]')) {
                // v2.4.3：松手才 seek。参数是 seek_position（秒），不是百分比。
                var seekTo = Math.max(0, Math.round(Number(target.value)));
                if (!isFinite(seekTo)) return;
                haRunAction(target, function () {
                    return haCallService('media_player', 'media_seek', {
                        entity_id: entity, seek_position: seekTo
                    });
                }, '跳到 ' + haClock(seekTo));
            } else if (target.matches('select[data-ha-media-source]')) {
                // v2.5.2（W2）：音源是 <select>，只能在选值后的 change 里读。
                // 旧代码放在 haHandleAction 的 click 分支：展开下拉时 click 先到，
                // 读到的是**选择前**的旧值；真正的 change 又没有任何分支 ⇒
                // 新音源永远发不出去，反而每次点开下拉都重发一次当前音源。
                var pickedSource = target.value;
                if (!pickedSource) return;
                haRunAction(target, function () {
                    return haCallService('media_player', 'select_source', {
                        entity_id: entity, source: pickedSource
                    });
                }, '已切换音源');
            } else if (target.matches('select[data-ha-fan]')) {
                var fan = target.value;
                haRunAction(target, function () {
                    return haCallService('climate', 'set_fan_mode', {
                        entity_id: entity, fan_mode: fan
                    });
                }, '风速已设置：' + haFanLabel(fan));
            } else if (target.matches('input[data-ha-kelvin]')) {
                // 色温下发用 K（HA 2022.11 起 set_temperature/色温走 color_temp_kelvin；
                // 旧 mireds 字段已 deprecated，面板不再回退写它）。
                var kelvin = Math.round(Number(target.value));
                if (!isFinite(kelvin)) return;
                haRunAction(target, function () {
                    return haCallService('light', 'turn_on', {
                        entity_id: entity, color_temp_kelvin: kelvin
                    });
                }, '色温已设置：' + kelvin + 'K');
            } else if (target.matches('select[data-ha-effect]')) {
                var effect = target.value;
                haRunAction(target, function () {
                    return haCallService('light', 'turn_on', {
                        entity_id: entity, effect: effect
                    });
                }, '效果已设置：' + effect);
            } else if (target.matches('select[data-ha-swing]')) {
                var swing = target.value;
                haRunAction(target, function () {
                    return haCallService('climate', 'set_swing_mode', {
                        entity_id: entity, swing_mode: swing
                    });
                }, '摆风已设置：' + haSwingLabel(swing));
            } else if (target.matches('select[data-ha-preset]')) {
                var preset = target.value;
                haRunAction(target, function () {
                    return haCallService('climate', 'set_preset_mode', {
                        entity_id: entity, preset_mode: preset
                    });
                }, '预设已设置：' + haPresetLabel(preset));
            }
        }

        function haHandleInput(event) {
            var target = event.target;
            if (!target || !target.matches) return;
            var isLight = target.matches('input[data-ha-light]');
            var isKelvin = target.matches('input[data-ha-kelvin]');
            var isVolume = target.matches('input[data-ha-volume]');
            var isCoverPos = target.matches('input[data-ha-cover-pos]');
            var isFanPct = target.matches('input[data-ha-fan-pct]');
            var isSeek = target.matches('input[data-ha-seek]');
            if (!isLight && !isKelvin && !isVolume && !isCoverPos && !isFanPct && !isSeek) return;
            // v2.5.2（W4 配套）：input 事件是拖动中的唯一通用凭据（iOS Safari 拖动
            // range 时 activeElement 还是 body）。记住"正在拖"，让媒体详情的
            // 就地刷新不要用服务端旧值把手指下的滑杆拽回去。
            markUserInput(target);
            var card = haActionScope(target);
            if (!card) return;
            if (isSeek) {
                // v2.4.3：拖动进度条只回显时间与填充条，松手（change）才发 media_seek。
                var seekPos = Math.max(0, Number(target.value) || 0);
                var max = Number(target.max) || 0;
                var fill = max > 0 ? (seekPos / max) * 100 : 0;
                target.style.setProperty('--fill', fill.toFixed(1) + '%');
                var posNode = card.querySelector('[data-ha-media-pos]');
                if (posNode) posNode.textContent = haClock(seekPos);
                return;
            }
            if (isCoverPos || isFanPct) {
                // v2.4.0：拖动只回显数字，松手（change）才发服务
                var pctLabel = card.querySelector(
                    isCoverPos ? '.cover-pos-value' : '.fan-pct-value');
                if (pctLabel) {
                    pctLabel.textContent = String(Math.round(Number(target.value)) || 0) + '%';
                }
                target.style.setProperty('--val', (Number(target.value) || 0) + '%');
                return;
            }
            if (isVolume) {
                // 拖动中只回显数字与填充；真值等服务端回帧再对齐（与亮度滑杆同口径）
                var num = card.querySelector('.media-vol-num');
                if (num) num.textContent = String(Math.round(Number(target.value)) || 0);
                target.style.setProperty('--val', (Number(target.value) || 0) + '%');
                return;
            }
            if (isLight) {
                var label = card.querySelector('.light-value');
                if (label) {
                    label.innerHTML = escapeHtml(String(target.value)) + '<span class="unit">%</span>';
                }
                target.style.setProperty('--val', target.value + '%');
                return;
            }
            var kelvinLabel = card.querySelector('.kelvin-value');
            if (kelvinLabel) {
                kelvinLabel.innerHTML = escapeHtml(String(Math.round(Number(target.value)))) +
                    '<span class="unit">K</span>';
            }
            var span = Number(target.max) - Number(target.min);
            var pct = span > 0 ? ((Number(target.value) - Number(target.min)) / span) * 100 : 0;
            target.style.setProperty('--val', Math.max(0, Math.min(100, pct)) + '%');
        }

        function bindHaControls() {
            var grid = document.getElementById('haDeviceGrid');
            if (grid) {
                grid.addEventListener('click', haHandleAction);
                grid.addEventListener('change', haHandleChange);
                grid.addEventListener('input', haHandleInput);
                // 点卡片本体 → 打开详情；点卡片里的控件（电源/模式/滑杆/下拉）
                // 一律不拦截，否则轻点滑杆也会弹面板。判据用控件白名单，
                // 不用坐标：键盘/读屏触发的 click 一样走这条。
                grid.addEventListener('click', function (event) {
                    var target = event.target;
                    if (!target || !target.closest) return;
                    if (target.closest(
                        '[data-ha-power],[data-ha-mode],[data-ha-temp-step],[data-ha-media],input,select,button,a,label')) return;
                    var card = target.closest('.ha-device');
                    if (!card) return;
                    openHaDetail(card.getAttribute('data-ha-entity') || '');
                });
                // 卡片有 tabindex="0"：Enter / 空格等价于点击（卡片内的按钮自己
                // 处理按键，只有焦点落在卡片本身时才开面板）。
                grid.addEventListener('keydown', function (event) {
                    if (event.key !== 'Enter' && event.key !== ' ') return;
                    var card = event.target && event.target.closest
                        ? event.target.closest('.ha-device') : null;
                    if (!card || event.target !== card) return;
                    event.preventDefault();
                    openHaDetail(card.getAttribute('data-ha-entity') || '');
                });
                grid.addEventListener('focusout', function () {
                    // 滑杆/下拉失焦后补一轮刷新；在途响应曾因焦点保护跳过渲染。
                    setTimeout(function () { loadHaDevices(); }, 80);
                });
            }
            var sceneRow = document.getElementById('sceneRow');
            if (sceneRow) {
                sceneRow.addEventListener('click', function (event) {
                    var card = event.target && event.target.closest
                        ? event.target.closest('.scene-card') : null;
                    if (!card) return;
                    var id = card.getAttribute('data-ha-scene-id') || '';
                    var kind = card.getAttribute('data-ha-scene-kind') || 'scene';
                    var nameEl = card.querySelector('.scene-card-name');
                    var name = nameEl ? nameEl.textContent : '场景';
                    if (!id) return;
                    // v2.5.2（W5）：script.* 属于 script 域（script.turn_on），
                    // 此前只分了 button 与 scene，脚本卡发 scene.turn_on 永远不执行，
                    // 却弹"已执行"的假成功。button 仍是 input_button.press，scene 不变。
                    var domain = 'scene';
                    var service = 'turn_on';
                    if (kind === 'button') {
                        domain = 'input_button';
                        service = 'press';
                    } else if (kind === 'script') {
                        domain = 'script';
                        service = 'turn_on';
                    }
                    haRunAction(card, function () {
                        return haCallService(domain, service, { entity_id: id });
                    }, (kind === 'button' ? '已触发：' : '已执行：') + name);
                    card.classList.add('is-running');
                    setTimeout(function () { card.classList.remove('is-running'); }, 500);
                });
            }
        }

        // ========== v2.3.2：HA 设备详情面板 ==========
        // 卡片上只能放一格主控件（灯=亮度、空调=模式/环温），像色温、效果、
        // 摆风、预设这些都必须有第二层。点卡片本体开详情，点卡片里的控件
        // 不拦截——判据见 bindHaControls 的 click 分支。
        //
        // 与开窗器抽屉同一条硬约束：面板必须是 body 级单例。卡片在滚动容器
        // 里，且 hover 带 transform，塞在卡片内会被裁切/锁死定位。
        let _haDetailId = null;
        // v2.5.3（W10）：打开详情的那张卡（关闭时把焦点还回去；若卡片被轮询替换，
        // 关闭时按 entity 重新找到新卡）。不是节点永久引用——只是优先尝试。
        let _haDetailOpener = null;

        /** 动作上下文：卡片内的控件取所在卡片，详情面板内的控件取面板本身。
         *  两者都带 data-ha-entity，后续服务调用只用这一处解析。 */
        function haActionScope(node) {
            if (!node || !node.closest) return null;
            const card = node.closest('.ha-device');
            if (card) return card;
            const panel = node.closest('#haDetailPanel');
            if (panel && panel.getAttribute('data-ha-entity')) return panel;
            return null;
        }

        function haSwingLabel(mode) {
            const map = {
                on: '开', off: '关', auto: '自动', vertical: '上下',
                horizontal: '左右', both: '上下+左右', swing: '摆动', fixed: '固定',
            };
            return map[mode] || String(mode || '—');
        }

        /** v2.4.3：摆风能力表 → 分段按钮。上下与左右各一组、各自回写自己的属性，
         *  互不覆盖（HA 侧本来就是两套独立属性 + 两个独立服务）。 */
        function haSwingChips(attr, modes, current, online) {
            return modes.map(function (mode) {
                const pressed = current === mode;
                return '<button class="bento-chip' + (pressed ? ' active' : '') +
                    '" type="button" aria-pressed="' + pressed + '"' +
                    ' data-ha-' + attr + '="' + escapeHtml(mode) + '"' +
                    (online ? '' : ' disabled') + '>' +
                    escapeHtml(haSwingLabel(mode)) + '</button>';
            }).join('');
        }

        function haPresetLabel(mode) {
            const map = {
                none: '无', eco: '节能', away: '离家', boost: '强力',
                comfort: '舒适', home: '在家', sleep: '睡眠', activity: '活动',
            };
            return map[mode] || String(mode || '—');
        }

        function haDeviceByEntity(entityId) {
            const list = HA_STATE.devices || [];
            for (let i = 0; i < list.length; i++) {
                if (list[i] && list[i].entity_id === entityId) return list[i];
            }
            return null;
        }

        function ensureHaDetailSheet() {
            const existing = document.getElementById('haDetailRoot');
            if (existing) return existing;
            const root = document.createElement('div');
            root.id = 'haDetailRoot';
            root.className = 'sheet-root';
            root.setAttribute('onkeydown', "if(event.key==='Escape'){closeHaDetail()}");
            root.innerHTML = '<div class="sheet-mask" onclick="closeHaDetail()"></div>' +
                '<div class="sheet-panel" id="haDetailPanel" role="dialog" aria-modal="true"' +
                ' aria-labelledby="haDetailTitle"></div>';
            document.body.appendChild(root);
            // 监听绑在面板节点上：内容每次刷新都换 innerHTML，绑在子节点上会丢。
            const panel = root.querySelector('#haDetailPanel');
            panel.addEventListener('click', haHandleAction);
            panel.addEventListener('change', haHandleChange);
            panel.addEventListener('input', haHandleInput);
            panel.addEventListener('focusout', function () {
                setTimeout(function () { loadHaDevices(); }, 80);
            });
            return root;
        }

        function openHaDetail(entityId) {
            const d = haDeviceByEntity(entityId);
            if (!d) {
                showToast('设备信息已刷新，请再点一次', 'warn');
                return;
            }
            // v2.5.3（W10）：opener 取该实体在网格里的卡（鼠标点卡片空白处时
            // activeElement 还是 body，不能只靠 activeElement）。
            _haDetailOpener = _haFindCardByEntity(document.getElementById('haDeviceGrid'), entityId)
                || document.activeElement || null;
            _haDetailId = entityId;
            ensureHaDetailSheet();
            renderHaDetail();
            const root = document.getElementById('haDetailRoot');
            if (root) root.className = 'sheet-root is-open';
            document.body.classList.add('sheet-locked');
            const btn = document.querySelector('#haDetailPanel .sheet-close');
            if (btn) btn.focus();
        }

        function closeHaDetail() {
            const root = document.getElementById('haDetailRoot');
            if (root) root.className = 'sheet-root';
            document.body.classList.remove('sheet-locked');
            _haDetailId = null;
            // v2.5.3（W10）：关闭时把焦点还给 opener；卡片已被换掉则按 entity
            // 在网格里找回当前那张卡（它带 tabindex="0"）。
            const opener = _haDetailOpener;
            _haDetailOpener = null;
            if (opener) {
                let target = opener;
                if (!target.isConnected) {
                    const entity = target.getAttribute ? (target.getAttribute('data-ha-entity') || '') : '';
                    target = _haFindCardByEntity(document.getElementById('haDeviceGrid'), entity);
                }
                if (target && target.focus) {
                    try { target.focus({ preventScroll: true }); } catch (e) {
                        try { target.focus(); } catch (e2) { /* 已不可聚焦 */ }
                    }
                }
            }
        }

        /** 轮询刷新时若面板开着：把新数据灌回面板。
         *  手指正按在滑杆/下拉上就跳过这一轮，否则拖到一半控件被重建。 */
        function refreshHaDetail() {
            const panel = document.getElementById('haDetailPanel');
            if (!panel || !_haDetailId) return;
            const active = document.activeElement;
            if (active && panel.contains(active)) {
                const tag = String(active.tagName || '').toUpperCase();
                if (tag === 'INPUT' || tag === 'SELECT') return;
            }
            if (!haDeviceByEntity(_haDetailId)) {
                closeHaDetail();
                return;
            }
            // v2.4.3：媒体详情就地打补丁，不重建 innerHTML——用户点报"播放/点音量
            // 有点卡卡的"，根因是每轮刷新都把整块面板重建（封面 <img> 重新拉取、
            // 按钮节点被换掉、整块重排）。patch 成功就不再走 renderHaDetail()。
            const d = haDeviceByEntity(_haDetailId);
            if (d && d.domain === 'media_player' && _haDetailPatchMedia(d)) return;
            renderHaDetail();
        }

        /** v2.5.2（W4）：媒体详情的**结构**签名。只有控件有无/选项列表这类结构变化
         *  才允许整块重绘；值变化尽量就地 patch（避免封面 <img> 重新拉取、按钮节点
         *  被换掉、用户焦点丢失）。封面 URL 与专辑文本变化不算结构（可就地更新），
         *  封面/专辑的**有无**才算（决定 img / album 节点是否存在）。 */
        function _haMediaStructSig(d) {
            const sources = Array.isArray(d.sources) ? d.sources : [];
            const canVolume = d.can_volume === true
                || (d.can_volume === undefined && d.volume !== null && d.volume !== undefined);
            return [
                ((Number(d.duration) || 0) > 0 && d.can_seek !== false) ? 'seek' : '',
                d.can_prev !== false ? 'prev' : '',
                d.can_next !== false ? 'next' : '',
                canVolume ? 'vol' : '',
                d.can_repeat ? 'repeat' : '',
                d.can_shuffle ? 'shuffle' : '',
                (d.can_source && sources.length) ? 'src:' + sources.join('\u0001') : '',
                (typeof d.art === 'string' && d.art) ? 'art' : '',
                d.album ? 'album' : '',
            ].join('|');
        }

        /** v2.4.3：媒体详情就地更新（进度/时间/曲名/播放态），不重建 DOM。
         *  v2.5.2（W4）：补齐静音/音量/随机/循环/音源/专辑/封面、按钮 active 与
         *  aria、面板 data-ha-* 状态位。返回 false 表示结构变了 → 上层整块重绘；
         *  重绘只发生在控件增删/音源列表变化的少数时刻。 */
        function _haDetailPatchMedia(d) {
            const panel = document.getElementById('haDetailPanel');
            if (!panel || panel.getAttribute('data-ha-type') !== 'media_player') return false;
            if (panel._haMediaStruct !== _haMediaStructSig(d)) return false;
            const online = !!d.online;
            const dur = Number(d.duration) || 0;
            const pos = Number(d.position) || 0;
            const seek = panel.querySelector('input[data-ha-seek]');
            // v3.0.4：can_seek=false 时不显示进度条；结构变化（出现/消失）都必须
            // 交回整块重绘，否则不支持 seek 的播放器每轮刷新都会被误判成结构变化。
            const wantSeek = dur > 0 && d.can_seek !== false;
            if (wantSeek && !seek) return false;
            if (!wantSeek && seek) return false;
            if (seek) {
                // 拖动中（input 事件会给 USER_INPUT_AT 打点；iOS 不设 activeElement）
                // 不碰 max/value/填充，免得把拇指下的滑杆拽回去。
                if (!userInteracting(seek)) {
                    seek.max = String(Math.round(dur));
                    seek.value = String(Math.round(Math.min(pos, dur)));
                    seek.style.setProperty('--fill',
                        ((Math.min(pos, dur) / Math.max(dur, 1)) * 100).toFixed(1) + '%');
                    const posNode = panel.querySelector('[data-ha-media-pos]');
                    if (posNode) posNode.textContent = haClock(pos);
                }
                const durNode = panel.querySelector('[data-ha-media-dur]');
                if (durNode) durNode.textContent = haClock(dur);
            }
            const stateText = !online ? '不可用' : (d.playing ? '播放中' : '待机');
            const state = panel.querySelector('.ha-detail-state');
            if (state && state.textContent !== stateText) state.textContent = stateText;
            const playing = !!d.playing;
            // 面板根状态位（W7 后与控件标记 data-ha-shuffle / data-ha-repeat 分名）。
            // 以前 patch 不写这里：点完随机/循环后一旦轮询走 patch，下一次点击读到的
            // 就是打开面板时的旧状态，发出与界面相反的命令。
            // media_player 的 data-ha-on 是 playing（不是 d.on）；播放键的
            // 「静音且未在播放 → 先取消静音」判据靠它区分"起播"与"暂停"。
            panel.setAttribute('data-ha-on', d.playing ? '1' : '0');
            panel.setAttribute('data-ha-muted', d.muted ? '1' : '0');
            panel.setAttribute('data-ha-shuffle-on', d.shuffle ? '1' : '0');
            panel.setAttribute('data-ha-repeat-mode', String(d.repeat || 'off'));
            const hero = panel.querySelector('.ha-detail-power');
            if (hero) {
                hero.disabled = !online;
                const heroLabel = (playing ? '暂停' : '播放') + (d.name || '');
                if (hero.getAttribute('aria-label') !== heroLabel) {
                    hero.setAttribute('aria-label', heroLabel);
                }
                if (hero.getAttribute('aria-pressed') !== String(playing)) {
                    hero.setAttribute('aria-pressed', String(playing));
                    hero.classList.toggle('is-on', playing);
                    hero.innerHTML = playing ? HA_PAUSE_SVG : HA_PLAY_SVG;
                }
            }
            const ctl = panel.querySelector('.media-btn[data-ha-media]');
            if (ctl) {
                ctl.disabled = !online;
                if (ctl.getAttribute('aria-label') !== (playing ? '暂停' : '播放')) {
                    ctl.setAttribute('aria-label', playing ? '暂停' : '播放');
                    ctl.innerHTML = playing ? HA_PAUSE_SVG : HA_PLAY_SVG;
                }
            }
            const prev = panel.querySelector('.media-btn[data-ha-media-prev]');
            if (prev) prev.disabled = !(online && d.can_prev !== false);
            const next = panel.querySelector('.media-btn[data-ha-media-next]');
            if (next) next.disabled = !(online && d.can_next !== false);
            const mute = panel.querySelector('.media-btn[data-ha-media-mute]');
            if (mute) {
                const muteLabel = d.muted ? '取消静音' : '静音';
                if (mute.getAttribute('aria-label') !== muteLabel) {
                    mute.setAttribute('aria-label', muteLabel);
                }
                mute.disabled = !(online && d.can_mute !== false);
                const muteIcon = d.muted ? HA_MUTE_SVG : HA_VOL_SVG;
                if (mute.innerHTML !== muteIcon) mute.innerHTML = muteIcon;
            }
            const volInput = panel.querySelector('input[data-ha-volume]');
            if (volInput) {
                volInput.disabled = !online;
                if (!userInteracting(volInput)) {
                    const vol = (typeof d.volume === 'number')
                        ? Math.max(0, Math.min(100, Math.round(d.volume))) : 0;
                    if (String(volInput.value) !== String(vol)) volInput.value = String(vol);
                    volInput.style.setProperty('--val', vol + '%');
                    const volNum = panel.querySelector('.media-vol-num');
                    if (volNum && volNum.textContent !== String(vol)) volNum.textContent = String(vol);
                }
            }
            const shuffleBtn = panel.querySelector('.media-btn[data-ha-shuffle]');
            if (shuffleBtn) {
                shuffleBtn.classList.toggle('active', !!d.shuffle);
                shuffleBtn.disabled = !online;
                shuffleBtn.setAttribute('aria-pressed', d.shuffle ? 'true' : 'false');
            }
            const repeatBtn = panel.querySelector('.media-btn[data-ha-repeat]');
            if (repeatBtn) {
                repeatBtn.disabled = !online;
                repeatBtn.setAttribute('aria-pressed',
                    (d.repeat && d.repeat !== 'off') ? 'true' : 'false');
                const repeatText = '循环：' + _haRepeatLabel(d.repeat);
                const labelNode = repeatBtn.querySelector('.media-btn-txt');
                if (labelNode && labelNode.textContent !== repeatText) {
                    labelNode.textContent = repeatText;
                }
            }
            const srcSelect = panel.querySelector('select[data-ha-media-source]');
            if (srcSelect) {
                srcSelect.disabled = !online;
                // 用户正停在下拉上时不回写（refreshHaDetail 顶层也挡了 INPUT/SELECT）。
                if (document.activeElement !== srcSelect && d.source &&
                        srcSelect.value !== String(d.source)) {
                    srcSelect.value = String(d.source);
                }
            }
            const album = panel.querySelector('.ha-detail-album');
            if (album) {
                const albumText = d.album || '';
                if (album.textContent !== albumText) album.textContent = albumText;
            }
            const artUrl = (typeof d.art === 'string') ? d.art : '';
            const artImg = panel.querySelector('.media-art img');
            if (artImg && artUrl && artImg.getAttribute('src') !== artUrl) {
                artImg.setAttribute('src', artUrl);
            }
            const title = panel.querySelector('.sheet-title');
            if (title && d.name && title.textContent !== d.name) title.textContent = d.name;
            const track = panel.querySelector('.ha-detail-track');
            if (track && track.textContent !== (d.track || '待机')) track.textContent = d.track || '待机';
            const artist = panel.querySelector('.ha-detail-artist');
            if (artist && artist.textContent !== (d.artist || d.name || '')) {
                artist.textContent = d.artist || d.name || '';
            }
            return true;
        }

        function _haInfoRow(label, value) {
            if (!value) return '';
            return '<div class="ha-info-row"><span class="ha-info-label">' + escapeHtml(label) +
                '</span><span class="ha-info-value">' + escapeHtml(value) + '</span></div>';
        }

        function _haRoomPickerButton(d) {
            if (!d || !d.device_id) return '';
            return '<button class="btn btn-slate btn-sm" type="button" data-room-picker="1" data-room-kind="ha"' +
                ' data-room-device-id="' + escapeHtml(String(d.device_id)) +
                '" data-room-area-id="' + escapeHtml(String(d.area_id || '')) +
                '" data-room-inherited="' + (d.area_inherited === true ? '1' : '0') + '"' +
                ' data-room-current-name="' + escapeHtml(String(d.room || '')) +
                '" data-room-device-name="' + escapeHtml(String(d.name || '')) +
                '" onclick="openRoomPickerFromButton(this)">设置房间</button>';
        }

        /** 灯/空调详情共用的标题与电源行。 */
        function _haDetailHead(d, stateText) {
            // v2.3.6：媒体实体的主按钮是**播放/暂停**，不是电源——媒体没有统一的
            // turn_on/turn_off 语义（有的平台 turn_on 会把进度条拉回 0），HA 自己的
            // 卡片用的也是 media_play_pause。此前这里一律画电源键，且动作处理器
            // 把 media_player 当 light 发 light.turn_on（对 media 实体必然失败）。
            var heroBtn;
            if (d.domain === 'media_player') {
                heroBtn = '<button class="ha-detail-power' + (d.playing ? ' is-on' : '') + '" type="button"' +
                    ' aria-pressed="' + (d.playing ? 'true' : 'false') + '"' +
                    ' aria-label="' + (d.playing ? '暂停' : '播放') + escapeHtml(d.name || '') + '"' +
                    ' data-ha-media="1"' + (d.online ? '' : ' disabled') + '>' +
                    (d.playing ? HA_PAUSE_SVG : HA_PLAY_SVG) + '</button>';
            } else if (d.domain === 'light' || d.domain === 'climate') {
                heroBtn = '<button class="ha-detail-power' + (d.on ? ' is-on' : '') + '" type="button"' +
                    ' aria-pressed="' + (d.on ? 'true' : 'false') + '"' +
                    ' aria-label="' + (d.on ? '关闭' : '打开') + escapeHtml(d.name || '') + '"' +
                    ' data-ha-power="1"' + (d.online ? '' : ' disabled') + '>' +
                    HA_POWER_SVG + '</button>';
            } else {
                // v2.3.9：窗帘/门锁/开关/风扇/传感器没有统一的"电源"语义。此前这里
                // 一律画电源键，而动作处理器对未知域默认发 light.turn_on——点下去
                // 必然失败。这几类改用各自的动作按钮（见 _haDetailActions）。
                heroBtn = '';
            }
            return '<div class="sheet-head">' +
                    '<div class="sheet-head-main">' +
                        '<div class="sheet-title" id="haDetailTitle">' + escapeHtml(d.name || '未命名设备') + '</div>' +
                        '<div class="sheet-sub">' + escapeHtml(
                            [d.room || '未分配', d.model || d.type_label || '']
                                .filter(Boolean).join(' · ')) + '</div>' +
                    '</div>' +
                    '<button class="sheet-close" type="button" onclick="closeHaDetail()" aria-label="关闭">✕</button>' +
                '</div>' +
                '<div class="ha-detail-hero">' +
                    '<div class="ha-detail-identity">' +
                        '<span class="ha-detail-icon">' + haIconSvg(d.domain) + '</span>' +
                        '<span class="ha-detail-state">' + escapeHtml(stateText) + '</span>' +
                    '</div>' +
                    heroBtn +
                '</div>';
        }

        function _haDetailLight(d) {
            const level = Number(d.level) || 0;
            const online = !!d.online;
            let html = _haDetailHead(d, !online ? '不可用' : (d.on ? '已开启' : '已关闭'));
            if (d.supports_brightness !== false) {
                html += '<div class="sheet-sec">' +
                    '<div class="sheet-sec-title">亮度</div>' +
                    '<div class="ha-detail-row">' +
                        '<div class="ha-detail-value light-value">' + level +
                            '<span class="unit">%</span></div>' +
                        '<input class="bento-slider ha-detail-slider" type="range" min="0" max="100" value="' +
                            level + '" style="--val:' + level + '%" data-ha-light="1" aria-label="' +
                            escapeHtml((d.name || '') + ' 亮度') + '"' + (online ? '' : ' disabled') + '>' +
                    '</div>' +
                    '<div class="sheet-tip">松手即下发；拖动过程中数字实时跟随。</div>' +
                '</div>';
            }
            const minK = Number(d.min_kelvin);
            const maxK = Number(d.max_kelvin);
            if (d.supports_color_temp && isFinite(minK) && isFinite(maxK) && maxK > minK) {
                const kelvin = isFinite(Number(d.kelvin)) && d.kelvin
                    ? Math.round(Number(d.kelvin)) : Math.round((minK + maxK) / 2);
                const pct = ((kelvin - minK) / (maxK - minK)) * 100;
                html += '<div class="sheet-sec">' +
                    '<div class="sheet-sec-title">色温</div>' +
                    '<div class="ha-detail-row">' +
                        '<div class="ha-detail-value kelvin-value">' + kelvin +
                            '<span class="unit">K</span></div>' +
                        '<input class="bento-slider ha-detail-slider ha-kelvin-slider" type="range" min="' +
                            Math.round(minK) + '" max="' + Math.round(maxK) + '" step="50" value="' +
                            kelvin + '" style="--val:' + pct.toFixed(1) + '%" data-ha-kelvin="1"' +
                            ' aria-label="' + escapeHtml((d.name || '') + ' 色温') + '"' +
                            (online ? '' : ' disabled') + '>' +
                    '</div>' +
                    '<div class="ha-detail-scale"><span>暖 ' + Math.round(minK) + 'K</span>' +
                        '<span>冷 ' + Math.round(maxK) + 'K</span></div>' +
                '</div>';
            }
            const effects = d.effects || [];
            if (effects.length) {
                const options = effects.map(function (item) {
                    return '<option value="' + escapeHtml(item) + '"' +
                        (d.effect === item ? ' selected' : '') + '>' + escapeHtml(item) + '</option>';
                }).join('');
                html += '<div class="sheet-sec">' +
                    '<div class="sheet-sec-title">效果</div>' +
                    '<select class="bento-select ha-detail-select" data-ha-effect="1" aria-label="' +
                        escapeHtml((d.name || '') + ' 效果') + '"' + (online ? '' : ' disabled') + '>' +
                        options + '</select>' +
                '</div>';
            }
            return html;
        }

        function _haDetailClimate(d) {
            const online = !!d.online;
            const min = isFinite(Number(d.min_temp)) ? Number(d.min_temp) : 16;
            const max = isFinite(Number(d.max_temp)) && Number(d.max_temp) > min
                ? Number(d.max_temp) : 30;
            const step = isFinite(Number(d.target_step)) && Number(d.target_step) > 0
                ? Number(d.target_step) : 0.5;
            const canStep = online && d.target !== null && d.target !== undefined
                && isFinite(Number(d.target));
            const current = (d.current === null || d.current === undefined)
                ? '—' : haNumberText(d.current);
            let html = _haDetailHead(d, !online ? '不可用'
                : (d.on ? haModeLabel(d.mode) + '中' : '已关闭'));

            html += '<div class="sheet-sec">' +
                '<div class="sheet-sec-title">温度</div>' +
                '<div class="ha-temp-wrap">' +
                    '<button class="ha-temp-step" type="button" data-ha-temp-step="-' + step + '"' +
                        ' aria-label="降低目标温度"' + (canStep ? '' : ' disabled') + '>−</button>' +
                    '<div class="ha-temp-copy">' +
                        '<span class="ha-temp-value-wrap"><input class="ha-temp-value ha-temp-input" type="number" inputmode="decimal" step="' +
                            escapeHtml(String(step)) + '" min="' + escapeHtml(String(min)) + '" max="' +
                            escapeHtml(String(max)) + '" value="' +
                            escapeHtml(d.target === null || d.target === undefined ? '' : String(d.target)) +
                            '" data-ha-temp="1" aria-label="目标温度（可直接输入）"' +
                            (online ? '' : ' disabled') + '><span class="degree">°</span></span>' +
                        '<span class="ha-temp-current">室温 ' + escapeHtml(current) + '°C' +
                            (d.humidity === null || d.humidity === undefined
                                ? '' : ' · 湿度 ' + escapeHtml(String(d.humidity)) + '%') + '</span>' +
                    '</div>' +
                    '<button class="ha-temp-step" type="button" data-ha-temp-step="' + step + '"' +
                        ' aria-label="提高目标温度"' + (canStep ? '' : ' disabled') + '>+</button>' +
                '</div>' +
                '<div class="ha-detail-scale"><span>' + Math.round(min) + '°C</span>' +
                    '<span>' + Math.round(max) + '°C</span></div>' +
            '</div>';

            let modes = (d.hvac_modes || []).filter(function (mode) { return mode !== 'off'; });
            if (!modes.length) modes = ['cool', 'heat', 'fan_only', 'auto'];
            if (d.mode && d.mode !== 'off' && modes.indexOf(d.mode) < 0) modes.push(d.mode);
            const chips = modes.map(function (mode) {
                return '<button class="bento-chip' + (d.mode === mode ? ' active' : '') +
                    '" type="button" aria-pressed="' + (d.mode === mode) + '" data-ha-mode="' +
                    escapeHtml(mode) + '"' + (online ? '' : ' disabled') + '>' +
                    escapeHtml(haModeLabel(mode)) + '</button>';
            }).join('');
            html += '<div class="sheet-sec">' +
                '<div class="sheet-sec-title">模式</div>' +
                '<div class="mode-grid ha-detail-modes">' + chips + '</div>' +
            '</div>';

            const fanModes = (d.fan_modes || []).slice();
            if (d.fan && fanModes.indexOf(d.fan) < 0) fanModes.push(d.fan);
            if (fanModes.length) {
                html += '<div class="sheet-sec">' +
                    '<div class="sheet-sec-title">风速</div>' +
                    '<select class="bento-select ha-detail-select" data-ha-fan="1" aria-label="' +
                        escapeHtml((d.name || '') + ' 风速') + '"' + (online ? '' : ' disabled') + '>' +
                        fanModes.map(function (mode) {
                            return '<option value="' + escapeHtml(mode) + '"' +
                                (d.fan === mode ? ' selected' : '') + '>' +
                                escapeHtml(haFanLabel(mode)) + '</option>';
                        }).join('') +
                    '</select>' +
                '</div>';
            }

            // v2.4.3：摆风拆成**上下 / 左右两组独立控件**（用户点报"只有开关没有左右"）。
            // 依据：HA 的 swing_mode 与 swing_horizontal_mode 是两套独立属性+独立服务
            // （_ACTIONS.climate 里就是 swing / swing_h 两个动作），后端 api.py 也早已
            // 同时下发两组能力表；此前前端只画了上下那一组，左右等于没做。
            const swingsV = d.swing_modes || [];
            const swingsH = d.swing_horizontal_modes || [];
            if (swingsV.length || swingsH.length) {
                html += '<div class="sheet-sec">' +
                    '<div class="sheet-sec-title">摆风</div>';
                if (swingsV.length) {
                    html += '<div class="sheet-row-label">上下</div>' +
                        '<div class="sheet-chip-row">' +
                        haSwingChips('swing', swingsV, d.swing_mode, online) +
                        '</div>';
                }
                if (swingsH.length) {
                    html += '<div class="sheet-row-label">左右</div>' +
                        '<div class="sheet-chip-row">' +
                        haSwingChips('swing-h', swingsH, d.swing_horizontal_mode, online) +
                        '</div>';
                }
                html += '</div>';
            }

            // v2.4.3：预设（不是模式）也是独立能力——后端早就有 preset/preset_modes，
            // 卡片上的 data-ha-preset-mode 处理器也早就在，详情页此前没画出来。
            const detailPresets = d.preset_modes || [];
            if (detailPresets.length) {
                html += '<div class="sheet-sec">' +
                    '<div class="sheet-sec-title">预设</div>' +
                    '<div class="sheet-chip-row">' +
                    detailPresets.map(function (mode) {
                        // 注意字段名：api.py 下发的是 preset_mode（不是 preset）。
                        return '<button class="bento-chip' + (d.preset_mode === mode ? ' active' : '') +
                            '" type="button" aria-pressed="' + (d.preset_mode === mode) + '"' +
                            ' data-ha-preset-mode="' + escapeHtml(mode) + '"' +
                            (online ? '' : ' disabled') + '>' +
                            escapeHtml(haPresetLabel(mode)) + '</button>';
                    }).join('') +
                    '</div>' +
                '</div>';
            }

            return html;
        }

        function _haRepeatLabel(mode) {
            if (mode === 'all') return '列表';
            if (mode === 'one') return '单曲';
            return '关';
        }

        /** 媒体详情：封面/曲目/进度 + 上一首/播放暂停/下一首 + 音量静音音源随机循环。
         *  按实体能力位出现（can_prev/can_volume/...），不假造不支持的按钮。 */
        function _haDetailMedia(d) {
            const online = !!d.online;
            const dis = online ? '' : ' disabled';
            const dur = Number(d.duration) || 0;
            const pos = Number(d.position) || 0;
            const pct = dur > 0 ? Math.max(0, Math.min(100, (pos / dur) * 100)) : 0;
            const art = (typeof d.art === 'string') ? d.art : '';
            const canVolume = d.can_volume === true
                || (d.can_volume === undefined && d.volume !== null && d.volume !== undefined);
            const sources = Array.isArray(d.sources) ? d.sources : [];
            const vol = (typeof d.volume === 'number')
                ? Math.max(0, Math.min(100, Math.round(d.volume))) : 0;
            let html = _haDetailHead(d, !online ? '不可用' : (d.playing ? '播放中' : '待机'));
            html += '<div class="sheet-sec">' +
                '<div class="sheet-sec-title">正在播放</div>' +
                '<div class="ha-detail-media-head">' +
                    (art
                        ? '<div class="media-art"><img src="' + escapeHtml(art) +
                          '" alt="" loading="lazy" onerror="this.parentNode.classList.add(\'noart\');this.remove()"></div>'
                        : '<div class="media-art noart"></div>') +
                    '<div class="ha-detail-media-copy">' +
                        '<div class="ha-detail-track">' + escapeHtml(d.track || '待机') + '</div>' +
                        '<div class="ha-detail-artist">' + escapeHtml(d.artist || d.name || '') + '</div>' +
                        (d.album ? '<div class="ha-detail-album">' + escapeHtml(d.album) + '</div>' : '') +
                    '</div>' +
                '</div>' +
                (dur > 0 && d.can_seek !== false
                    // v2.4.3：进度条改为**可拖动**（此前是纯 div，用户点报"不能滑动播放"）。
                    // input 事件只回显时间与填充，松开（change）才发 media_seek——
                    // 一次拖动几十个 input，每个都发服务会把 HA 服务队列打满。
                    ? '<input class="media-seek" type="range" min="0" max="' + Math.round(dur) +
                      '" step="1" value="' + Math.round(pos) + '" data-ha-seek="1"' +
                      ' style="--fill:' + pct.toFixed(1) + '%" aria-label="播放进度"' + dis + '>' +
                      '<div class="media-time"><span data-ha-media-pos>' + escapeHtml(haClock(pos)) +
                        '</span><span data-ha-media-dur>' + escapeHtml(haClock(dur)) + '</span></div>'
                    : '') +
                '<div class="ha-detail-ctrl">' +
                    (d.can_prev !== false
                        ? '<button class="media-btn" type="button" data-ha-media-prev="1" aria-label="上一曲"' +
                          dis + '>' + HA_PREV_SVG + '</button>'
                        : '') +
                    '<button class="media-btn primary" type="button" data-ha-media="1" aria-label="' +
                        (d.playing ? '暂停' : '播放') + '"' + dis + '>' +
                        (d.playing ? HA_PAUSE_SVG : HA_PLAY_SVG) + '</button>' +
                    (d.can_next !== false
                        ? '<button class="media-btn" type="button" data-ha-media-next="1" aria-label="下一曲"' +
                          dis + '>' + HA_NEXT_SVG + '</button>'
                        : '') +
                '</div>' +
                '<div class="ha-detail-extras">' +
                    (canVolume
                        ? '<div class="media-vol"><button class="media-mini" type="button" data-ha-media-mute="1" aria-label="' +
                          (d.muted ? '取消静音' : '静音') + '"' +
                          (online && d.can_mute !== false ? '' : ' disabled') + '>' +
                          (d.muted ? HA_MUTE_SVG : HA_VOL_SVG) + '</button>' +
                          '<input class="bento-slider media-slider" type="range" min="0" max="100" step="1" value="' +
                          escapeHtml(String(vol)) + '" data-ha-volume="1" aria-label="音量"' + dis + '>' +
                          '<span class="media-vol-num">' + escapeHtml(String(vol)) + '</span></div>'
                        : '') +
                    (d.can_repeat
                        ? '<button class="media-btn" type="button" data-ha-repeat="1" aria-label="切换循环模式"' +
                          ' aria-pressed="' + (d.repeat && d.repeat !== 'off' ? 'true' : 'false') + '"' +
                          dis + '><span class="media-btn-txt">循环：' + escapeHtml(_haRepeatLabel(d.repeat)) +
                          '</span></button>'
                        : '') +
                    (d.can_shuffle
                        ? '<button class="media-btn' + (d.shuffle ? ' active' : '') +
                          '" type="button" data-ha-shuffle="1" aria-label="切换随机播放"' +
                          ' aria-pressed="' + (d.shuffle ? 'true' : 'false') + '"' + dis +
                          '><span class="media-btn-txt">随机</span></button>'
                        : '') +
                '</div>' +
            '</div>';
            if (d.can_source && sources.length) {
                html += '<div class="sheet-sec">' +
                    '<div class="sheet-sec-title">音源</div>' +
                    '<select class="bento-select media-source" data-ha-media-source="1" aria-label="音源"' +
                        dis + '>' +
                        sources.map(function (src) {
                            return '<option value="' + escapeHtml(src) + '"' +
                                (d.source === src ? ' selected' : '') + '>' + escapeHtml(src) + '</option>';
                        }).join('') +
                    '</select>' +
                '</div>';
            }
            return html;
        }

        /** v2.3.9：新接入类型共用的详情页（状态 + 动作 + 读数），只读类型不画假按钮。 */
        function _haDetailGeneric(d) {
            var domain = d.domain || '';
            var online = !!d.online;
            var html = _haDetailHead(d, online ? haSubText(d) : '不可用');
            var actions = [];
            if (domain === 'cover') {
                actions = [['open', '打开'], ['close', '关闭'], ['stop', '停止']];
            } else if (domain === 'lock') {
                actions = d.locked ? [['unlock', '开锁']] : [['lock', '上锁']];
            } else if (domain === 'switch' || domain === 'fan' || domain === 'input_boolean') {
                actions = [['toggle', d.on ? '关闭' : '打开']];
            } else if (domain === 'button') {
                actions = [['press', '按下执行']];
            }
            if (actions.length) {
                html += '<div class="sheet-sec">' +
                    '<div class="sheet-sec-title">操作</div>' +
                    '<div class="ha-detail-actions">' +
                    actions.map(function (pair) {
                        return '<button class="lock-button" type="button" data-ha-cmd="' + pair[0] + '"' +
                            (online ? '' : ' disabled') + '>' + escapeHtml(pair[1]) + '</button>';
                    }).join('') +
                    '</div></div>';
            }
            var readings = Array.isArray(d.readings) ? d.readings : [];
            if (readings.length) {
                html += '<div class="sheet-sec"><div class="sheet-sec-title">读数</div>' +
                    readings.map(function (r) {
                        return _haInfoRow(String(r.label || ''),
                            String(r.value == null ? '' : r.value) + String(r.unit || ''));
                    }).join('') +
                    '</div>';
            }
            if (domain === 'cover') {
                var pos = (d.position === null || d.position === undefined)
                    ? '不支持' : (Math.round(Number(d.position)) + '%');
                var posVal = (d.position === null || d.position === undefined)
                    ? 0 : Math.round(Number(d.position));
                if (d.supports_position !== false) {
                    // v2.4.0：开合度滑杆（此前只有开/合/停三颗钮，调不到 30% 这种位置）
                    html += '<div class="sheet-sec">' +
                        '<div class="sheet-sec-title">开合度</div>' +
                        '<div class="ha-detail-row">' +
                            '<div class="ha-detail-value cover-pos-value">' + posVal + '%</div>' +
                            '<input class="bento-slider ha-detail-slider" type="range" min="0" max="100" step="1" value="' +
                                posVal + '" style="--val:' + posVal + '%" data-ha-cover-pos="1"' +
                                ' aria-label="开合度"' +
                                (online ? '' : ' disabled') + '>' +
                        '</div></div>';
                }
                html += '<div class="sheet-sec"><div class="sheet-sec-title">行程</div>' +
                    _haInfoRow('开合度', pos) +
                    _haInfoRow('运动状态', d.moving ? '动作中' : '静止') +
                    '</div>';
            }
            if (domain === 'fan') {
                var fanPct = (d.percentage === null || d.percentage === undefined)
                    ? -1 : Math.round(Number(d.percentage));
                if (fanPct >= 0) {
                    html += '<div class="sheet-sec">' +
                        '<div class="sheet-sec-title">风速</div>' +
                        '<div class="ha-detail-row">' +
                            '<div class="ha-detail-value fan-pct-value">' + fanPct + '%</div>' +
                            '<input class="bento-slider ha-detail-slider" type="range" min="0" max="100" step="10" value="' +
                                fanPct + '" style="--val:' + fanPct + '%" data-ha-fan-pct="1"' +
                                ' aria-label="风速百分比"' +
                                (online ? '' : ' disabled') + '>' +
                        '</div></div>';
                }
                if (d.preset_mode) {
                    html += '<div class="sheet-sec"><div class="sheet-sec-title">档位</div>' +
                        _haInfoRow('当前档位', String(d.preset_mode)) + '</div>';
                }
            }
            if (domain === 'alarm') {
                // v2.4.0：安防面板只读（arm/disarm 多要 code，Web 侧也不提供绕过）
                html += '<div class="sheet-sec"><div class="sheet-sec-title">布防状态</div>' +
                    _haInfoRow('当前', String(d.value || '—')) +
                    _haInfoRow('原始状态', String(d.alarm_state || '')) +
                    (d.triggered === true ? _haInfoRow('告警', '正在报警') : '') +
                    '</div>';
            }
            return html;
        }

        function renderHaDetail() {
            const panel = document.getElementById('haDetailPanel');
            const d = _haDetailId ? haDeviceByEntity(_haDetailId) : null;
            if (!panel || !d) return;
            const domain = d.domain || 'unknown';
            // 上下文属性挂在面板上：面板内的控件通过 haActionScope 取到它们。
            panel.setAttribute('data-ha-entity', String(d.entity_id || ''));
            panel.setAttribute('data-ha-type', domain);
            // media_player 的 data-ha-on 是 playing（不是 d.on）；播放键的
            // 「静音且未在播放 → 先取消静音」判据靠它区分"起播"与"暂停"。
            panel.setAttribute('data-ha-on',
                (domain === 'media_player' ? d.playing : d.on) ? '1' : '0');
            panel.setAttribute('data-ha-target', d.target === null || d.target === undefined ? '' : String(d.target));
            panel.setAttribute('data-ha-min', d.min_temp == null ? '' : String(d.min_temp));
            panel.setAttribute('data-ha-max', d.max_temp == null ? '' : String(d.max_temp));
            panel.setAttribute('data-ha-step', (isFinite(Number(d.target_step)) && Number(d.target_step) > 0)
                ? String(Number(d.target_step)) : '0.5');
            panel.setAttribute('data-ha-muted', d.muted ? '1' : '0');
            // v2.5.1：随机/循环是 media_player 专属状态，只在媒体实体上挂。
            // 以前无条件 setAttribute，看完媒体再看空调时面板还留着
            // data-ha-shuffle → closest() 把面板当按钮，点摆风弹"随机播放"。
            // v2.5.2（W7）：状态位改名 data-ha-shuffle-on / data-ha-repeat-mode——
            // 按钮的控件标记仍是 data-ha-shuffle / data-ha-repeat，两者绝不能再同名。
            if (domain === 'media_player') {
                panel.setAttribute('data-ha-shuffle-on', d.shuffle ? '1' : '0');
                panel.setAttribute('data-ha-repeat-mode', String(d.repeat || 'off'));
            } else {
                panel.removeAttribute('data-ha-shuffle-on');
                panel.removeAttribute('data-ha-repeat-mode');
            }
            // v2.5.3（W10）：整块 innerHTML 重绘会带走焦点节点。先记下焦点身份
            // （data-ha-* 控件属性 / .sheet-close），重绘后按签名找回。
            const activeBefore = document.activeElement;
            const focusSig = activeBefore && panel.contains(activeBefore)
                ? _haFocusSig(activeBefore) : null;

            let html = '';
            if (domain === 'light') {
                html = _haDetailLight(d);
            } else if (domain === 'climate') {
                html = _haDetailClimate(d);
            } else if (domain === 'media_player') {
                html = _haDetailMedia(d);
            } else if (domain === 'sensor') {
                html = _haDetailHead(d, d.online ? '在线' : '不可用') +
                    '<div class="sheet-sec">' +
                        '<div class="sheet-sec-title">读数</div>' +
                        '<div class="ha-detail-value">' + escapeHtml(String(d.value == null ? '—' : d.value)) +
                            '<span class="unit">' + escapeHtml(String(d.unit || '')) + '</span></div>' +
                        (d.sub ? '<div class="sheet-tip">' + escapeHtml(d.sub) + '</div>' : '') +
                    '</div>';
            } else if (domain === 'cover' || domain === 'switch' || domain === 'fan' ||
                       domain === 'input_boolean' || domain === 'lock' || domain === 'button' ||
                       domain === 'binary_sensor' || domain === 'other' ||
                       domain === 'alarm') {
                // v2.3.9：新接入类型走同一套详情（动作按钮按域给，读数随载荷）
                html = _haDetailGeneric(d);
            } else {
                // keypad / voice / 未知类型：只读信息，不伪造控制。
                html = _haDetailHead(d, d.online ? '在线' : '不可用');
            }

            var roomButton = _haRoomPickerButton(d);
            html += '<div class="sheet-sec">' +
                '<div class="sheet-sec-title">信息</div>' +
                _haInfoRow('房间', (d.room || '未分配') + (d.area_inherited === true ? '（继承自父设备）' : '')) +
                (roomButton ? '<div class="sheet-actions" style="margin-top:8px;">' + roomButton + '</div>' : '') +
                _haInfoRow('类型', d.type_label || domain) +
                _haInfoRow('型号', d.model || '') +
                _haInfoRow('厂商', d.manufacturer || '') +
                _haInfoRow('集成', (d.platforms || []).join(' / ')) +
                _haInfoRow('实体', d.entity_id || '') +
            '</div>';
            panel.innerHTML = html;
            if (focusSig) _haApplyFocusSig(panel, focusSig);
            // v2.5.2（W4）：记下本块 DOM 是按哪个结构渲染的；_haDetailPatchMedia
            // 只在签名一致时就地 patch，不一致（控件增删、音源列表变化）才重绘。
            if (domain === 'media_player') {
                panel._haMediaStruct = _haMediaStructSig(d);
            } else {
                delete panel._haMediaStruct;
            }
        }

        // ========== Web 房间栏（v2.2.1）==========
        // 卡片全部留在 DOM（每个网关一个 devices-<entryId> 容器，display:contents
        // 合并进同一个 room-grid）；切房间/搜索/只看在线只切换 hidden，
        // 不重建卡片，滑块/控制/设置抽屉与既有状态刷新链路保持原样。
        function _roomOfCard(card) {
            return (card.getAttribute('data-room') || '').trim();
        }

        function _cardIsOnline(card) {
            const dot = card.querySelector('.dev-dot');
            return !!(dot && dot.classList && dot.classList.contains('dot-online'));
        }

        function _roomTabHtml(key, label, count, active) {
            return '<button class="room-tab' + (active ? ' active' : '') +
                '" type="button" data-room="' + escapeHtml(key) + '">' +
                escapeHtml(label) + '<span class="cnt">' + count + '</span></button>';
        }

        function syncRoomUI() {
            const grid = document.getElementById('roomDeviceGrid');
            const haGrid = document.getElementById('haDeviceGrid');
            const tabsEl = document.getElementById('roomTabs');
            const bar = document.getElementById('roomBar');
            if (!grid) return;

            const cards = Array.from(grid.querySelectorAll('.device-item'));
            if (haGrid) cards.push(...Array.from(haGrid.querySelectorAll('.device-item')));
            const openerCards = cards.filter(card =>
                !(card.classList && card.classList.contains('ha-device')));
            const otherCards = cards.filter(card =>
                !!(card.classList && card.classList.contains('ha-device')));
            const roomOrder = [];
            const roomCounts = {};
            let unassigned = 0;
            let onlineTotal = 0;
            for (const card of cards) {
                const room = _roomOfCard(card);
                if (room) {
                    if (!roomCounts[room]) {
                        roomCounts[room] = 0;
                        roomOrder.push(room);
                    }
                    roomCounts[room]++;
                } else {
                    unassigned++;
                }
                if (_cardIsOnline(card)) onlineTotal++;
            }
            // 场景/快捷的房间也可能没有受支持的设备卡；把这类房间并入
            // 房间栏，否则该房间的场景只能在「全屋」里看到。
            const sceneRowForRooms = document.getElementById('sceneRow');
            if (sceneRowForRooms) {
                for (const sceneCard of sceneRowForRooms.querySelectorAll('.scene-card')) {
                    const sceneRoom = (sceneCard.getAttribute('data-room') || '').trim();
                    if (sceneRoom && !Object.prototype.hasOwnProperty.call(roomCounts, sceneRoom)) {
                        roomCounts[sceneRoom] = 0;
                        roomOrder.push(sceneRoom);
                    }
                }
            }
            // v2.3.0：HA 区域注册表顺序（客厅/展厅/会议室/办公室/厕所/测试区）优先；
            // 测试替身没有 HA_STATE 时保持旧顺序，老断言不受影响。
            if (typeof HA_STATE !== 'undefined'
                    && Array.isArray(HA_STATE.areaOrder) && HA_STATE.areaOrder.length) {
                const areaIndex = {};
                HA_STATE.areaOrder.forEach((name, index) => { areaIndex[name] = index; });
                const prefIndex = {};
                if (typeof HA_ROOM_PREFERENCE !== 'undefined') {
                    HA_ROOM_PREFERENCE.forEach((name, index) => { prefIndex[name] = index; });
                }
                roomOrder.sort((a, b) => {
                    const pa = Object.prototype.hasOwnProperty.call(prefIndex, a)
                        ? prefIndex[a] : 9999;
                    const pb = Object.prototype.hasOwnProperty.call(prefIndex, b)
                        ? prefIndex[b] : 9999;
                    if (pa !== pb) return pa - pb;
                    const ai = Object.prototype.hasOwnProperty.call(areaIndex, a)
                        ? areaIndex[a] : 9999;
                    const bi = Object.prototype.hasOwnProperty.call(areaIndex, b)
                        ? areaIndex[b] : 9999;
                    return ai - bi;
                });
            }

            // v2.4.9：**不再**把"有区域、没设备"的区域补进房间栏（用户 2026-12-18
            // 定案：没有设备的房间不显示）。区域名单仍参与上面那步排序（areaIndex），
            // 只是不再占一个 tab——房间栏恒等于"真的有卡片的房间"。
            // 别再加回来：2.4.6 加过一版，用户看到一堆空房间，要求撤掉。

            const showBar = roomOrder.length > 0;
            if (bar) bar.hidden = !showBar;
            if (showBar) {
                const valid = ['all'].concat(roomOrder);
                if (unassigned > 0) valid.push('__unassigned__');
                if (valid.indexOf(ROOM_STATE.current) < 0) ROOM_STATE.current = 'all';
                const sig = 'on|' + roomOrder.map(r => r + ':' + roomCounts[r]).join('|') +
                    '|u:' + unassigned + '|total:' + cards.length;
                if (tabsEl && sig !== ROOM_TAB_SIG) {
                    let tabHtml = _roomTabHtml('all', '全屋', cards.length, ROOM_STATE.current === 'all');
                    for (const room of roomOrder) {
                        tabHtml += _roomTabHtml(room, room, roomCounts[room], ROOM_STATE.current === room);
                    }
                    if (unassigned > 0) {
                        tabHtml += _roomTabHtml('__unassigned__', '未分配', unassigned,
                            ROOM_STATE.current === '__unassigned__');
                    }
                    tabsEl.innerHTML = tabHtml;
                    ROOM_TAB_SIG = sig;
                }
            } else {
                ROOM_STATE.current = 'all';
                if (tabsEl && ROOM_TAB_SIG !== 'off') {
                    tabsEl.innerHTML = '';
                    ROOM_TAB_SIG = 'off';
                }
            }

            if (tabsEl) {
                for (const tab of tabsEl.querySelectorAll('.room-tab')) {
                    tab.classList.toggle('active', tab.getAttribute('data-room') === ROOM_STATE.current);
                }
            }
            grid.setAttribute('data-room-mode', showBar ? 'on' : 'off');
            grid.setAttribute('data-room-view', ROOM_STATE.current === 'all' ? 'all' : 'room');
            if (haGrid) {
                haGrid.setAttribute('data-room-mode', showBar ? 'on' : 'off');
                haGrid.setAttribute('data-room-view', ROOM_STATE.current === 'all' ? 'all' : 'room');
            }

            // 场景/快捷：全屋显示全部；进房间后只显示该房间的。
            // 无房间的快捷按钮（如全局开/关窗）只在全屋出现，不塞进「未分配」。
            const sceneRowEl = document.getElementById('sceneRow');
            const sceneBarEl = document.getElementById('sceneBar');
            const sceneCountEl = document.getElementById('sceneCount');
            if (sceneRowEl) {
                let visibleScenes = 0;
                for (const sceneCard of sceneRowEl.querySelectorAll('.scene-card')) {
                    const sceneRoom = (sceneCard.getAttribute('data-room') || '').trim();
                    const sceneInRoom = ROOM_STATE.current === 'all'
                        || (!!sceneRoom && sceneRoom === ROOM_STATE.current);
                    sceneCard.hidden = !sceneInRoom;
                    if (sceneInRoom) visibleScenes++;
                }
                if (sceneBarEl) sceneBarEl.hidden = visibleScenes === 0;
                if (sceneCountEl) setTextIfChanged(sceneCountEl, String(visibleScenes));
            }

            const query = ROOM_STATE.search.trim().toLowerCase();
            const scope = ROOM_STATE.scope || 'all';
            let currentTotal = 0;
            let currentOnline = 0;
            let currentOpeners = 0;
            let currentOther = 0;
            let visible = 0;
            let visibleOpeners = 0;
            let visibleOther = 0;
            for (const card of cards) {
                const room = _roomOfCard(card);
                const inRoom = ROOM_STATE.current === 'all'
                    || (ROOM_STATE.current === '__unassigned__' ? !room : room === ROOM_STATE.current);
                const online = _cardIsOnline(card);
                const isOther = !!(card.classList && card.classList.contains('ha-device'));
                if (inRoom) {
                    currentTotal++;
                    if (online) currentOnline++;
                    if (isOther) currentOther++; else currentOpeners++;
                }
                // v2.5.2（W1）：优先读卡片根的 data-ha-search（各卡型统一挂：
                // 名称 + 类型 + 实体 id / 开窗器的名称 + SN）。旧卡/测试桩没有该属性
                // 时回退旧判据，保持兼容。
                const searchAttr = card.getAttribute ? card.getAttribute('data-ha-search') : null;
                let haystack;
                if (searchAttr) {
                    haystack = String(searchAttr).toLowerCase();
                } else {
                    const nameEl = card.querySelector('.dev-name-text');
                    const snEl = card.querySelector('.device-sn');
                    haystack = ((nameEl ? nameEl.textContent : '') + ' ' +
                        (snEl ? snEl.textContent : '')).toLowerCase();
                }
                const matchesSearch = !query || haystack.indexOf(query) >= 0;
                const matchesOnline = !ROOM_STATE.onlyOnline || online;
                const matchesScope = scope === 'all'
                    || (scope === 'other' ? isOther : !isOther);
                const show = inRoom && matchesScope && matchesSearch && matchesOnline;
                card.hidden = !show;
                if (show) {
                    visible++;
                    if (isOther) visibleOther++; else visibleOpeners++;
                }
            }

            // 2026-12-28 审计 P3：分组可见性与计数跟随当前筛选。
            // 旧实现只在 renderHaDevices 写全屋总数，并靠 CSS
            // `.ha-group:has(.ha-group-body):not(:has(...))` 收起普通组：
            //  · 传感器组结构是 .ha-sensor-strip，不是 .ha-group-body，空组永远留下；
            //  · .ha-group-count 从不随房间/范围/在线/搜索变化。
            // 这里按组内 .device-item 的实际 hidden 状态统一处理，不依赖组内结构，
            // 因此 .ha-group-body 与 .ha-sensor-strip 都适用；回到 all 自动恢复。
            const groups = document.querySelectorAll('.ha-group');
            for (const group of groups) {
                const groupCards = group.querySelectorAll('.device-item');
                let shown = 0;
                for (const item of groupCards) {
                    if (!item.hidden) shown++;
                }
                group.hidden = shown === 0;
                const groupCountEl = group.querySelector('.ha-group-count');
                if (groupCountEl) setTextIfChanged(groupCountEl, String(shown));
            }

            const openerLabel = document.getElementById('openerGroupLabel');
            const openerCount = document.getElementById('openerCount');
            const haLabel = document.getElementById('haGroupLabel');
            const haCount = document.getElementById('haCount');
            if (openerLabel) {
                openerLabel.hidden = visibleOpeners === 0;
                if (openerCount) openerCount.textContent = visibleOpeners;
            }
            if (haLabel) {
                haLabel.hidden = visibleOther === 0;
                if (haCount) haCount.textContent = visibleOther;
            }

            const titleEl = document.getElementById('roomTitle');
            const subEl = document.getElementById('roomSub');
            if (titleEl) {
                setTextIfChanged(titleEl, ROOM_STATE.current === 'all'
                    ? '全屋设备'
                    : (ROOM_STATE.current === '__unassigned__' ? '未分配' : ROOM_STATE.current));
            }
            if (subEl) {
                let sub;
                if (ROOM_STATE.current === 'all') {
                    let gatewayCount = 0;
                    for (const item of document.querySelectorAll('#gatewayContainer .gateway-item')) {
                        gatewayCount++;
                    }
                    sub = gatewayCount + ' 台网关 · ' + openerCards.length + ' 台开窗器 · ' +
                        otherCards.length + ' 台其他 HA 设备';
                } else {
                    const label = ROOM_STATE.current === '__unassigned__' ? '未分配' : ROOM_STATE.current;
                    sub = label + ' · ' + currentOpeners + ' 台开窗器 · ' +
                        currentOther + ' 台其他设备';
                    if (ROOM_STATE.current !== '__unassigned__') sub += ' · 全屋 ' + cards.length + ' 台';
                }
                if (ROOM_STATE.search || ROOM_STATE.onlyOnline) sub += ' · 显示 ' + visible + ' 台';
                setTextIfChanged(subEl, sub);
            }

            const overviewEl = document.getElementById('overviewCounts');
            if (overviewEl) {
                let gatewayCount = 0;
                for (const item of document.querySelectorAll('#gatewayContainer .gateway-item')) {
                    gatewayCount++;
                }
                let onlineOverview = 0;
                for (const card of openerCards) if (_cardIsOnline(card)) onlineOverview++;
                setTextIfChanged(overviewEl, gatewayCount + ' 台网关 · ' + openerCards.length +
                    ' 台开窗器' + (openerCards.length ? ' · ' + onlineOverview + ' 台在线' : ''));
            }
            for (const item of document.querySelectorAll('#gatewayContainer .gateway-item')) {
                const entryId = (item.id || '').replace(/^gw-/, '');
                const countEl = document.getElementById('gw-count-' + entryId);
                const listEl = document.getElementById('devices-' + entryId);
                if (!countEl) continue;
                if (!listEl || item.classList.contains('is-disabled')) {
                    setTextIfChanged(countEl, '—');
                    continue;
                }
                const count = listEl.querySelectorAll('.device-item').length;
                setTextIfChanged(countEl, count + ' 台设备');
            }

            const emptyEl = document.getElementById('roomEmpty');
            if (emptyEl) {
                const emptyTitle = document.getElementById('roomEmptyTitle');
                const emptyDesc = document.getElementById('roomEmptyDesc');
                if (visible === 0) {
                    emptyEl.hidden = false;
                    if (cards.length === 0) {
                        // v2.5.4 后修（G-6）：没有任何卡片时，"真的为空"必须等
                        // /ha_overview 至少成功载入过一次才敢说。之前把加载失败/
                        // 尚未返回都显示成"暂无子设备"，用户会误以为设备丢了。
                        const haKnown = typeof HA_STATE !== 'undefined' && !!HA_STATE;
                        const haFailed = haKnown && HA_STATE.failed === true;
                        const haLoaded = haKnown && HA_STATE.loaded === true;
                        if (haFailed) {
                            if (emptyTitle) setTextIfChanged(emptyTitle, '全屋设备加载失败');
                            if (emptyDesc) setTextIfChanged(emptyDesc,
                                haLoaded ? '上一轮数据已保留；点击右上角刷新重试。'
                                    : '点击右上角刷新重试。');
                        } else if (!haLoaded) {
                            if (emptyTitle) setTextIfChanged(emptyTitle, '正在加载全屋设备…');
                            if (emptyDesc) setTextIfChanged(emptyDesc,
                                '稍候片刻，加载完成后会自动显示。');
                        } else {
                            if (emptyTitle) setTextIfChanged(emptyTitle, '暂无子设备');
                            if (emptyDesc) setTextIfChanged(emptyDesc,
                                '网关连接后，在 HA 里添加开窗器会自动出现在这里。');
                        }
                    } else {
                        if (emptyTitle) setTextIfChanged(emptyTitle, '没有符合条件的设备');
                        if (emptyDesc) setTextIfChanged(emptyDesc, '调整搜索或筛选条件试试。');
                    }
                } else {
                    emptyEl.hidden = true;
                }
            }

            const filterEl = document.getElementById('roomFilter');
            if (filterEl) {
                for (const btn of filterEl.querySelectorAll('.seg-btn')) {
                    btn.classList.toggle('active',
                        (btn.getAttribute('data-room-filter') === 'online') === ROOM_STATE.onlyOnline);
                }
            }
            const scopeEl = document.getElementById('roomScope');
            if (scopeEl) {
                for (const btn of scopeEl.querySelectorAll('.seg-btn')) {
                    btn.classList.toggle('active',
                        btn.getAttribute('data-room-scope') === scope);
                }
            }
        }

        function bindRoomControls() {
            const tabsEl = document.getElementById('roomTabs');
            if (tabsEl) {
                tabsEl.addEventListener('click', function (event) {
                    const tab = event.target && event.target.closest
                        ? event.target.closest('.room-tab') : null;
                    if (!tab) return;
                    ROOM_STATE.current = tab.getAttribute('data-room') || 'all';
                    syncRoomUI();
                    if (window.matchMedia && window.matchMedia('(max-width: 640px)').matches) {
                        const active = tabsEl.querySelector('.room-tab.active');
                        if (active && active.scrollIntoView) {
                            active.scrollIntoView({block: 'nearest', inline: 'center', behavior: 'smooth'});
                        }
                    }
                });
            }
            const filterEl = document.getElementById('roomFilter');
            if (filterEl) {
                filterEl.addEventListener('click', function (event) {
                    const btn = event.target && event.target.closest
                        ? event.target.closest('.seg-btn') : null;
                    if (!btn) return;
                    ROOM_STATE.onlyOnline = btn.getAttribute('data-room-filter') === 'online';
                    syncRoomUI();
                });
            }
            const scopeEl = document.getElementById('roomScope');
            if (scopeEl) {
                scopeEl.addEventListener('click', function (event) {
                    const btn = event.target && event.target.closest
                        ? event.target.closest('.seg-btn') : null;
                    if (!btn) return;
                    const scope = btn.getAttribute('data-room-scope') || 'all';
                    ROOM_STATE.scope = scope;
                    syncRoomUI();
                });
            }
            const searchEl = document.getElementById('roomSearchInput');
            if (searchEl) {
                searchEl.addEventListener('input', function () {
                    ROOM_STATE.search = searchEl.value || '';
                    syncRoomUI();
                });
            }
        }

        /** 登记/刷新设置抽屉的设备上下文；truthRev 只在 wind_lock_mode 的**有效
         *  真值**（'tilt'/'flat'/null）实际改变时递增，不随 dev/states 每轮
         *  新对象/新数组的身份变化（旧实现按对象身份判 changed，导致每轮轮询
         *  rev+1、点完后的乐观高亮一轮就被旧真值翻掉）。
         *  renderDevice（整建）与 loadDeviceState（每轮无感刷新）共用这一个出口，
         *  避免两份登记逻辑各自漏更（loadDeviceState 必须写回最新 dev/states）。 */
        function rememberDeviceCtx(entryId, dev, states, name) {
            if (!dev || !dev.id) return null;
            const prev = DEVICE_CTX[dev.id];
            const prevTruth = prev ? windLockTruthOf(dev.id) : null;
            const nextStates = Array.isArray(states) ? states : [];
            const next = {
                entryId: entryId || (prev && prev.entryId) || '',
                dev: dev,
                states: nextStates,
                name: name || (prev && prev.name)
                    || dev.name_by_user || dev.name || '未命名设备',
            };
            DEVICE_CTX[dev.id] = next;
            const nextTruth = windLockTruthOf(dev.id);
            next.truthRev = ((prev && prev.truthRev) || 0)
                + (nextTruth !== prevTruth ? 1 : 0);
            return next;
        }

        function loadDeviceState(dev, states, force) {
            if (!dev || !dev.id) return;
            const prevCtx = DEVICE_CTX[dev.id];
            rememberDeviceCtx(prevCtx ? prevCtx.entryId : '', dev, states,
                (prevCtx && prevCtx.name) || '');
            // 抽屉打开时跟着最新真值走：真值变了，或刚下发时的乐观高亮已因
            // ACK TTL 到期/版本不匹配而失效。拖动/原生弹窗期间不换 DOM（_maybe... 内判忙），
            // 挂起后由后续轮询补画。
            if (typeof _drawerDevId !== 'undefined' && _drawerDevId === dev.id) {
                if (!prevCtx || windLockTruthOf(dev.id) !== _drawerRenderedTruth
                        || windLockModeOf(dev.id) !== _drawerRenderedMode) {
                    _drawerRefreshPending = true;
                }
                _maybeRefreshDeviceDrawer(dev.id);
                // 宽双栏（dir-9）：右列「位置 / 开度」的独立滑杆（drawer-position-slider）
                // 与卡片大数字同源回写。拖动中跳过（用户的手在滑杆上），松手后的
                // 轮询或失败强制刷新（force）再同步真值；capability 未过时滑杆不存在，
                // 这一段自然跳过——绝不凭空补一个"能拖但发不出去"的控件。
                const drawerPanelForPos = document.getElementById('devSettingsPanel');
                const drawerPosSlider = drawerPanelForPos
                    ? drawerPanelForPos.querySelector('.drawer-position-slider') : null;
                if (drawerPosSlider) {
                    const drawerCover = findEntityState(dev, 'cover', 'cover', states);
                    const drawerPosRaw = drawerCover && drawerCover.attributes
                        ? drawerCover.attributes.position : undefined;
                    const drawerHasPos = drawerPosRaw !== undefined && drawerPosRaw !== null
                        && drawerPosRaw !== '' && isFinite(Number(drawerPosRaw));
                    const drawerPosBusy = Boolean(userInteracting(drawerPosSlider, force));
                    if (drawerHasPos && !drawerPosBusy) {
                        const drawerPosNumV = Math.round(Number(drawerPosRaw));
                        setValueIfChanged(drawerPosSlider, drawerPosNumV);
                        drawerPosSlider.style.setProperty('--p', drawerPosNumV + '%');
                        const drawerNumEl = drawerPanelForPos.querySelector('.drawer-pos-num');
                        if (drawerNumEl) setTextIfChanged(drawerNumEl, String(drawerPosNumV));
                        const drawerPctEl = drawerPanelForPos.querySelector('.drawer-pos-pct');
                        if (drawerPctEl) setTextIfChanged(drawerPctEl, '%');
                    }
                }
            }
            const stateEl = document.getElementById('dev-state-' + dev.id);
            if (!stateEl) return;
            try {
                // 2026-08-28 修复：用 API 返回的精确实体列表按 unique_id 锚点查找
                const coverEntity = findEntityState(dev, 'cover', 'cover', states);
                // v1.8.5（审计 G-4）：机型百分比能力（服务端 cover.py 暴露）。
                // 缺失视为"无能力"——只有显式 true 才渲染位置数值/滑块。
                const posCapable = !!(coverEntity && coverEntity.attributes
                    && coverEntity.attributes.position_capable);
                // 在线状态点: binary_sensor.*online*
                const onlineEntity = findEntityState(dev, 'binary_sensor', 'online', states);
                const dot = document.querySelector('#dev-' + dev.id + ' .dev-dot');
                if (dot) {
                    if (onlineEntity) {
                        setClassIfChanged(dot, 'dev-dot ' + (onlineEntity.state === 'on' ? 'dot-online' : 'dot-offline'));
                    } else {
                        // v1.7.31（D-1）：旧 else-if 用 cover unavailable 判设备离线
                        // ——cover 被 v1.7.20 定案钉死 available=True 且子设备本就没有
                        // online 实体（全集成唯一 online 传感器挂在网关上），该判据恒
                        // 假绿：设备断电失联仍亮绿点+陈旧状态，与 M-2 假绿灯纠偏同族。
                        // 改走业务真值源：status 传感器上报驱动、超时效转 unknown
                        // （sensor.py v1.6.12 陈旧判定）——无新鲜上报一律灰点未知。
                        const statusEntity = findEntityState(dev, 'sensor', 'status', states);
                        const fresh = !!statusEntity && !!statusEntity.state &&
                            statusEntity.state !== 'unknown' &&
                            statusEntity.state !== 'unavailable';
                        setClassIfChanged(dot, 'dev-dot ' + (fresh ? 'dot-online' : 'dot-unknown'));
                    }
                }
                // 电池电压: sensor.*battery*
                const batteryEntity = findEntityState(dev, 'sensor', 'battery', states);
                // v1.9.9：卡片状态色带。米家/华为/苹果的子设备瓦片都用"状态色"
                // 当第一眼信号（开=绿、关=灰、动作中=琥珀呼吸、离线=暗红）——
                // 比让人读一行"状态: 正在打开 | 在线 | 电量: 85% | 位置: 65%"
                // 快得多，尤其在手机上只扫一眼的时候。
                // 判据与上面那个状态点**同源**，不另算一套：两处若各判一遍，
                // 迟早出现"绿点配红边"这种自相矛盾的卡（M-2 假绿灯同族）。
                const cardEl = document.getElementById('dev-' + dev.id);
                if (cardEl) {
                    const st = coverEntity ? coverEntity.state : null;
                    const ds = coverEntity && coverEntity.attributes
                        ? coverEntity.attributes.device_status : null;
                    let cardState = 'unknown';
                    if (dot && dot.className.indexOf('dot-offline') >= 0) {
                        cardState = 'offline';
                    } else if (st === 'opening' || st === 'closing') {
                        cardState = 'moving';
                    } else if (st === 'open' || ds === 'open') {
                        cardState = 'open';
                    } else if (st === 'closed' || st === 'close' || ds === 'closed') {
                        cardState = 'closed';
                    }
                    setAttrIfChanged(cardEl, 'data-devstate', cardState);
                }
                // 速度/力度: number.*speed* / number.*strength*
                const speedEntity = findEntityState(dev, 'number', 'speed', states);
                const strengthEntity = findEntityState(dev, 'number', 'strength', states);
                // 更新速度/力度滑块：始终可用（与 HA 集成 number 实体一致），
                // 有上报数据时回显当前值，无数据时保持默认值 0 且可拖动。
                // v1.9.9：两条滑块已移进设置抽屉，作用域不再固定是 `#dev-*`
                // ——sliderInScope 先查卡片、再查当前打开着的抽屉（抽屉关着就不碰）。
                const speedSlider = sliderInScope(dev.id, 'speed-slider');
                if (speedSlider) {
                    speedSlider.disabled = false;
                    if (speedEntity && speedEntity.state !== 'unknown' && speedEntity.state !== 'unavailable'
                            && !userInteracting(speedSlider, force)) {
                        setValueIfChanged(speedSlider, speedEntity.state);
                        const valEl = sliderInScope(dev.id, 'speed-value');
                        if (valEl) setTextIfChanged(valEl, paramTextOf(speedEntity));
                    }
                }
                const strengthSlider = sliderInScope(dev.id, 'strength-slider');
                if (strengthSlider) {
                    strengthSlider.disabled = false;
                    if (strengthEntity && strengthEntity.state !== 'unknown' && strengthEntity.state !== 'unavailable'
                            && !userInteracting(strengthSlider, force)) {
                        setValueIfChanged(strengthSlider, strengthEntity.state);
                        const valEl = sliderInScope(dev.id, 'strength-value');
                        if (valEl) setTextIfChanged(valEl, paramTextOf(strengthEntity));
                    }
                }
                // 状态文本
                let statusText;
                if (coverEntity) {
                    const pos = coverEntity.attributes.position;
                    const state = coverEntity.state;
                    const devStatus = coverEntity.attributes.device_status;
                    // v2.0.10（审计 Q-11）：滑块与大号数字共用同一个"用户正在
                    // 拖动"判据——旧实现只给滑块加了 USER_INPUT 守卫，数字在
                    // 拖动中会被 2s/30s 轮询写回旧值，与拇指位置来回跳。
                    const slider = document.querySelector('#dev-' + dev.id + ' .position-slider');
                    // 宽双栏（dir-9）：抽屉里的 drawer-position-slider 是同一台
                    // 设备的第二个位置控件。拖动它时卡片大数字也必须受保护，
                    // 否则轮询会先把卡片数字写回旧值，syncWindowVisual 再拿
                    // 这个旧值去刷新抽屉大数字/窗，预览就会在手指下跳回去。
                    const drawerPosGuard = (typeof _drawerDevId !== 'undefined' && _drawerDevId === dev.id)
                        ? document.querySelector('#devSettingsPanel .drawer-position-slider') : null;
                    let interacting = slider ? userInteracting(slider, force) : false;
                    if (!interacting && drawerPosGuard) {
                        interacting = Boolean(userInteracting(drawerPosGuard, force));
                    }
                    // v2.0.5：大号位置读数与滑块同源；空值显示 --，不伪造 0%。
                    const posNumEl = document.getElementById('dev-pos-' + dev.id);
                    if (posNumEl && !interacting) {
                        setTextIfChanged(posNumEl,
                            (pos !== undefined && pos !== null && pos !== '') ? String(pos) : '--');
                    }
                    // WEB-293-1（2026-12-29 深审复核）：单位 span 此前只在整建时
                    // 按首屏位置烘焙——首屏缺失（未校准/离线）后轮询拿到位置也不
                    // 重建卡片，大数字永久丢「%」。无感刷新同步回写单位，与数字
                    // 同一守卫（拖动中不写）。
                    const posUnitEl = posNumEl ? posNumEl.nextElementSibling : null;
                    if (posUnitEl && posUnitEl.classList.contains('dev-position-unit') && !interacting) {
                        setTextIfChanged(posUnitEl,
                            (pos !== undefined && pos !== null && pos !== '') ? '%' : '');
                    }
                    if (state === 'open') statusText = '打开';
                    else if (state === 'closed' || state === 'close') statusText = '关闭';
                    else if (state === 'opening') statusText = '正在打开';
                    else if (state === 'closing') statusText = '正在关闭';
                    // v1.6.8：state 为 unknown 时按 device_status 属性兜底，
                    // 避免直接暴露英文 unknown/unavailable 给用户
                    else if (devStatus === 'open') statusText = '打开';
                    else if (devStatus === 'closed') statusText = '关闭';
                    // 用户定案：状态与位置同步——status 缺失但上报了 position 时，
                    // 按位置推导（0=关闭，>0=打开），避免「待上报 + 位置 65%」矛盾
                    else if (pos !== undefined && pos !== null && pos !== '') statusText = (Number(pos) > 0 ? '打开' : '关闭');
                    else if (state === 'unavailable') statusText = '离线';
                    else if (devStatus === 'connected' || state === 'unknown' || devStatus === 'unknown') statusText = '待上报';
                    else statusText = state;
                    // v1.7.12（审计 L-2）：position=null 实体（unavailable 时属性
                    // 可为 null）旧判只挡 undefined，会渲染成"位置: null%"并把
                    // slider.value 置成 "null"（数字输入被浏览器钳成 0）——同族
                    // 判空补齐 null/''（与上方 :565 推导分支同口径）
                    // v1.8.5（审计 G-4）：**只在机型有百分比能力时**才拼接这半行。
                    // 旧实现无条件拼，而瓷砖区按 position_capable 渲染 ⇒ 无能力机型
                    // 常态并排显示「不支持百分比定位」＋「位置: 65%」自相矛盾
                    //（服务侧同批已让 cover.py 不再给无能力机型写 position，这里
                    // 是前端侧的同判据收口——两层都判，防任一侧回潮）。
                    // v2.0.6：位置由上方大号数字承担，状态行不再重复一遍
                    // （旧版「状态: 打开 | 位置: 65%」与大数字 65% 并排出现两次）。
                    if (slider && pos !== undefined && pos !== null && pos !== ''
                            && !userInteracting(slider, force)) {
                        setValueIfChanged(slider, pos);
                        if (slider.nextElementSibling) {
                            setTextIfChanged(slider.nextElementSibling, pos + '%');
                        }
                    }
                    // 海天活水：大数字/滑块刷新后同步「会打开的窗」开度与模式
                    syncWindowVisual(dev.id);
                } else {
                    statusText = '无数据';
                }
                if (onlineEntity) statusText += ' · ' + (onlineEntity.state === 'on' ? '在线' : '离线');
                // v1.9.8：电池改百分比口径（换算与兜底统一在 batteryTextOf /
                // batteryPercent 里，面板只此一处出口——旧版这里与首屏占位各拼
                // 一份"电压: xV"，改口径要改两处，漏一处就两种文案并存）
                const batteryText = batteryTextOf(batteryEntity, coverEntity);
                if (batteryText) statusText += ' · ' + batteryText;
                setTextIfChanged(stateEl, statusText);
            } catch (e) {
                setTextIfChanged(stateEl, '加载失败');
            }
        }

        async function startPairing(entryId) {
            if (!confirm('确定要启动网关配对模式吗？\n配对期间请将子设备靠近网关。')) return;
            const statusEl = document.getElementById('gw-status-' + entryId);
            updateGatewayStatus(statusEl, 'pairing');
            // v1.6.3：SN 实时读 map，不再用渲染时烘焙的旧值/占位符
            const gatewaySn = GATEWAY_SN_BY_ENTRY[entryId] || '';
            // 审计 2026-09-30 G-1：进场时是否已有一个**未过期**的配对窗口。
            // 失败分支原本无条件 delete PAIRING_UNTIL：30s 后重复点「配对」而这次
            // HA 调用失败时，它删的是**上一个仍在生效**的窗口 ⇒ 服务端还在配对，
            // 徽标却回到"在线/未知"，与 G-1 要防的误判同源。有活窗口就保留它和它的
            // 定时器，照常显示"配对中"；没有才按失败清理。
            const prevLive = PAIRING_UNTIL[entryId] && Date.now() < PAIRING_UNTIL[entryId];
            // 与上面同一目的：让出点之前先记下，失败时决定"清"还是"留"。
            const abortPairing = () => {
                if (prevLive) { paintStatus('pairing'); return; }
                delete PAIRING_UNTIL[entryId];
                if (PAIRING_TIMERS[entryId]) {
                    clearTimeout(PAIRING_TIMERS[entryId].quick);
                    clearTimeout(PAIRING_TIMERS[entryId].close);
                    delete PAIRING_TIMERS[entryId];
                }
                // v1.6.3：失败不硬标 online（设备可能确实离线），回到未知由下次刷新判定
                paintStatus('unknown');
            };
            // 审计 2026-09-30 G-2：徽标一律**按 id 重取**后再写。上方 :1202 抓的
            // statusEl 是两次 await 之前的引用，容器一旦在往返期间被整体重建
            // （30s 静默刷新/手动刷新/needRebuild），写回就落在孤儿节点上——
            // 而 updateGatewayStatus 的守卫只护 badge-warn，此时页面是 badge-ok，
            // 于是"配对成功了却恒显示在线"，要等下一轮刷新才纠正。
            // 与 loadGatewayDevices/updateGatewayDevices 的 await 后重取同口径。
            const paintStatus = (kind) =>
                updateGatewayStatus(document.getElementById('gw-status-' + entryId), kind);
            try {
                const resp = await haApi('/window_controller_gateway/devices?config_entry_id=' + entryId);
                if (!resp.ok) throw new Error('HA API ' + resp.status);
                const devices = await resp.json();
                const gwDevice = devices.find(d => !d.via_device_id);
                if (!gwDevice) { showToast('未找到网关设备', 'err'); abortPairing(); return; }
                const pairResp = await haApi('/services/window_controller_gateway/start_pairing', 'POST', {
                    device_id: gwDevice.id, duration: 60
                });
                if (!pairResp.ok) throw new Error('HA API ' + pairResp.status);
                // v1.7.12（L-3）：配对服务确认受理后才开窗（60s 配对 + 5s 收尾），
                // 窗口结束时主动刷新一次恢复正常徽标判定
                PAIRING_UNTIL[entryId] = Date.now() + 65000;
                // 受理成功后立刻用**新引用**补写一次：若上方两次 await 期间发生过
                // 重建，此刻把徽标从"在线/检测中"纠正回"配对中"（此后窗口内的重建
                // 由 :746 的 PAIRING_UNTIL 判据自己渲染对）。
                paintStatus('pairing');
                showToast('配对模式已启动（60秒），请操作子设备', 'ok');
                // 审计 2026-09-30 G-1：两个 setTimeout 的句柄必须存下来并在重入时清。
                // 旧写法句柄一丢、startPairing 又没有重入闸：30s 后再点一次「配对」
                // （新窗口应到 t=95s），t=60s 时**上一次的**回调照样执行，把新窗口
                // delete 掉并重建列表 ⇒ 配对服务端仍生效的 30 多秒里徽标显示"在线"，
                // 用户误判失败反复点击——正是 :14-18 注释要防的场景。
                if (PAIRING_TIMERS[entryId]) {
                    clearTimeout(PAIRING_TIMERS[entryId].quick);
                    clearTimeout(PAIRING_TIMERS[entryId].close);
                }
                PAIRING_TIMERS[entryId] = {
                    quick: setTimeout(() => loadGatewayDevices(entryId, gatewaySn), 10000),
                    close: setTimeout(() => {
                        delete PAIRING_UNTIL[entryId];
                        delete PAIRING_TIMERS[entryId];
                        loadGatewayDevices(entryId, gatewaySn);
                    }, 60000)
                };
            } catch (e) {
                showToast('配对启动失败: ' + e.message, 'err');
                abortPairing();
            }
        }

        async function checkGatewayStatus(entryId) {
            // v1.6.3：SN 实时读 map；拿不到真实 SN 时明确报错，
            // 不再把占位符发给服务端静默 no-op 后弹「已发送」假成功
            const gatewaySn = GATEWAY_SN_BY_ENTRY[entryId] || '';
            if (!gatewaySn || gatewaySn === '未知') {
                showToast('该网关 SN 尚未识别，无法检查状态（稍后重试或点配对刷新）', 'err');
                return;
            }
            showToast('正在检查网关状态...', 'warn');
            try {
                const resp = await haApi('/services/window_controller_gateway/check_gateway_status', 'POST', { gateway_sn: gatewaySn });
                if (!resp.ok) throw new Error('HA API ' + resp.status);
                showToast('状态检查已发送', 'ok');
                // v1.7.5：状态检查后走静默更新（不 innerHTML 重建）——重建会
                // 重放 .device-item fadeUp 入场动画 + backdrop-filter 重排，
                // 手机端慢渲染＝控制后"闪一下"根因；桌面端快所以无感
                setTimeout(() => updateGatewayDevices(entryId, gatewaySn), 2000);
            } catch (e) {
                showToast('状态检查失败: ' + e.message, 'err');
                // v1.6.4：失败（含服务端"未找到网关"非 2xx）不保留旧徽标结论，
                // 回到"未知"由下次刷新重新判定
                updateGatewayStatus(document.getElementById('gw-status-' + entryId), 'unknown');
            }
        }

        // ========== 网关操作面板（v2.2.1）==========
        // 顶部网关变成瓦片后，配对/状态入口仍保留：点瓦片开本面板，或点
        // 「＋ 配对设备」在多网关间选择。复用 .sheet-root 骨架，不新增全局样式。
        function _gatewayInfoFromDom(entryId) {
            const item = document.getElementById('gw-' + entryId);
            if (!item) return null;
            const nameEl = item.querySelector('.gateway-name');
            const snEl = item.querySelector('.gateway-sn');
            const countEl = document.getElementById('gw-count-' + entryId);
            return {
                entryId: entryId,
                name: nameEl ? nameEl.textContent : '慧尖网关',
                sn: snEl ? snEl.textContent.replace(/^SN:?\s*/, '') : '未知',
                count: countEl ? countEl.textContent : '—',
                disabled: item.classList.contains('is-disabled'),
            };
        }

        // v2.5.3（W10）：网关 sheet 的 opener（关闭时还焦点）。
        let _gatewaySheetOpener = null;

        function ensureGatewaySheet() {
            const existing = document.getElementById('gwSheetRoot');
            if (existing) return existing;
            const root = document.createElement('div');
            root.id = 'gwSheetRoot';
            root.className = 'sheet-root';
            root.setAttribute('onkeydown', "if(event.key==='Escape'){closeGatewaySheet()}");
            root.innerHTML = '<div class="sheet-mask" onclick="closeGatewaySheet()"></div>' +
                '<div class="sheet-panel" id="gwSheetPanel" role="dialog" aria-modal="true"' +
                ' aria-labelledby="gwSheetTitle"></div>';
            document.body.appendChild(root);
            return root;
        }

        function closeGatewaySheet() {
            const root = document.getElementById('gwSheetRoot');
            if (root) root.className = 'sheet-root';
            document.body.classList.remove('sheet-locked');
            const opener = _gatewaySheetOpener;
            _gatewaySheetOpener = null;
            if (opener && opener.isConnected && opener.focus) {
                try { opener.focus({ preventScroll: true }); } catch (e) {
                    try { opener.focus(); } catch (e2) { /* 已不可聚焦 */ }
                }
            }
        }

        function _showGatewaySheet(panelHtml) {
            ensureGatewaySheet();
            const panel = document.getElementById('gwSheetPanel');
            if (!panel) return;
            // 只记 sheet 之外的焦点来源：从"选择网关"列表点进具体网关时，焦点
            // 仍在旧 panel 的条目上（马上被换掉），不能把它当 opener。
            const active = document.activeElement;
            if (active && active !== document.body && active !== document.documentElement &&
                    !(panel.contains && panel.contains(active))) {
                _gatewaySheetOpener = active;
            }
            panel.innerHTML = panelHtml;
            const root = document.getElementById('gwSheetRoot');
            if (root) root.className = 'sheet-root is-open';
            document.body.classList.add('sheet-locked');
            const closeBtn = panel.querySelector('.sheet-close');
            if (closeBtn) closeBtn.focus();
        }

        function openGatewaySheet(entryId) {
            const info = _gatewayInfoFromDom(entryId);
            if (!info) {
                showToast('网关信息已刷新，请再点一次', 'warn');
                return;
            }
            if (info.disabled) {
                showToast('该网关当前未启用，无法配对或检查状态', 'warn');
                return;
            }
            const safeEntry = jsAttr(entryId);
            _showGatewaySheet(
                '<div class="sheet-head"><div class="sheet-head-main">' +
                    '<div class="sheet-title" id="gwSheetTitle">网关操作</div>' +
                    '<div class="sheet-sub">' + escapeHtml(info.name) + ' · SN ' + escapeHtml(info.sn) + '</div>' +
                '</div><button class="sheet-close" type="button" onclick="closeGatewaySheet()" aria-label="关闭">✕</button></div>' +
                '<div class="gw-sheet-status">' +
                    '<span class="badge badge-info" id="gwSheetStatusBadge">' +
                        escapeHtml((document.getElementById('gw-status-' + entryId) || {}).textContent || '状态未知') +
                    '</span>' +
                    '<span>' + escapeHtml(info.count) + '</span>' +
                '</div>' +
                '<div class="gw-sheet-actions">' +
                    '<button class="btn btn-success" type="button" onclick="closeGatewaySheet();startPairing(\'' + safeEntry + '\')">🔗 开始配对</button>' +
                    '<button class="btn btn-slate" type="button" onclick="closeGatewaySheet();checkGatewayStatus(\'' + safeEntry + '\')">检查状态</button>' +
                '</div>' +
                '<div class="sheet-tip">配对启动后请在 60 秒内操作子设备；子设备靠近网关再试。</div>'
            );
        }

        function openGatewayPicker() {
            const itemEls = Array.from(
                document.querySelectorAll('#gatewayContainer .gateway-item:not(.is-disabled)'));
            if (itemEls.length === 0) {
                showToast('没有可用的网关', 'warn');
                return;
            }
            if (itemEls.length === 1) {
                openGatewaySheet(itemEls[0].id.replace(/^gw-/, ''));
                return;
            }
            let list = '';
            for (const item of itemEls) {
                const entryId = item.id.replace(/^gw-/, '');
                const info = _gatewayInfoFromDom(entryId);
                if (!info) continue;
                list += '<button class="gw-pick-item" type="button" onclick="openGatewaySheet(\'' +
                    jsAttr(entryId) + '\')"><span class="gw-avatar" aria-hidden="true"></span>' +
                    '<span class="gw-pick-main"><span class="gw-pick-name">' + escapeHtml(info.name) +
                    '</span><span class="gw-pick-sn">SN ' + escapeHtml(info.sn) + '</span></span>' +
                    '<span class="gw-pick-go">›</span></button>';
            }
            _showGatewaySheet(
                '<div class="sheet-head"><div class="sheet-head-main">' +
                    '<div class="sheet-title" id="gwSheetTitle">选择网关</div>' +
                    '<div class="sheet-sub">选择要配对子设备的 LoRa 网关</div>' +
                '</div><button class="sheet-close" type="button" onclick="closeGatewaySheet()" aria-label="关闭">✕</button></div>' +
                '<div class="gw-pick-list">' + list + '</div>'
            );
        }

        async function renameDevice(deviceId, entryId, currentName) {
            const newName = prompt('请输入新设备名称:', currentName);
            if (!newName || newName === currentName) return;
            // v1.7.12（第 6 轮审计 L-6）：客户端先行校验——旧版把纯空白/超长/
            // 含控制符的名字直发 HA 服务（服务端 name 只校 str 非空），
            // 设备最终显示空白名。trim 后判空 + 剔除控制字符。
            // 2026-12-28 审计 P3：上限与后端 device_manager.rename_device 一致（50 字），
            // 旧前端 64 会让 51–64 字在服务端失败。
            const cleaned = newName.replace(/[\u0000-\u001f\u007f]/g, '').trim();
            if (!cleaned) { showToast('名称不能为空', 'err'); return; }
            if (cleaned.length > 50) { showToast('名称过长（最多 50 字）', 'err'); return; }
            if (cleaned === currentName) return;
            showToast('正在重命名...', 'warn');
            try {
                const resp = await haApi('/services/window_controller_gateway/rename_device', 'POST', {
                    device_id: deviceId, name: cleaned
                });
                // 2026-12-28 审计 P3：把服务端拒绝原因（如「名称过长或设备不存在」）
                // 交给用户，而不是只回显状态码。
                if (!resp.ok) throw new Error(await haErrDetail(resp));
                showToast('重命名成功: ' + cleaned, 'ok');
                setTimeout(() => loadGatewayDevices(entryId, GATEWAY_SN_BY_ENTRY[entryId] || ''), 2000);
            } catch (e) {
                showToast('重命名失败: ' + e.message, 'err');
            }
        }

        // ========== Web「设置房间」（HA 区域 / area_id） ==========
        function _roomPickerHasOtherSheet() {
            return !!document.querySelector('.sheet-root.is-open');
        }

        function closeRoomPicker(force) {
            if (_roomPickerBusy && force !== true) return;
            const root = document.getElementById('roomPickerRoot');
            if (root && root.parentNode) root.parentNode.removeChild(root);
            _roomPickerCtx = null;
            _roomPickerBusy = false;
            if (!_roomPickerHasOtherSheet()) {
                document.body.classList.remove('sheet-locked');
            }
            const opener = _roomPickerOpener;
            _roomPickerOpener = null;
            if (opener && opener.isConnected && opener.focus) {
                try { opener.focus({ preventScroll: true }); } catch (e) {
                    try { opener.focus(); } catch (e2) { /* 已不可聚焦 */ }
                }
            }
        }

        async function openRoomPickerFromButton(button) {
            if (!button || !button.getAttribute) return;
            const deviceId = button.getAttribute('data-room-device-id') || '';
            if (!deviceId) {
                showToast('设备尚未同步，请刷新后再试', 'warn');
                return;
            }
            let payload;
            try {
                const resp = await haApi('/window_controller_gateway/areas');
                if (!resp.ok) throw new Error(await haErrDetail(resp));
                payload = await resp.json();
            } catch (e) {
                const msg = (e && e.message) || String(e);
                if (/HTTP\s*404|not found|unknown endpoint/i.test(msg)) {
                    showToast('当前集成尚未加载「设置房间」接口，请重启 Home Assistant 后再试', 'warn');
                } else {
                    showToast('读取房间列表失败: ' + msg, 'err');
                }
                return;
            }
            const areas = Array.isArray(payload && payload.areas)
                ? payload.areas.filter(function (item) {
                    return item && typeof item.area_id === 'string' && item.area_id
                        && typeof item.name === 'string' && item.name;
                })
                : [];
            const currentArea = button.getAttribute('data-room-area-id') || '';
            const currentName = button.getAttribute('data-room-current-name') || '';
            const inherited = button.getAttribute('data-room-inherited') === '1';
            const kind = button.getAttribute('data-room-kind') || 'ha';
            const deviceName = button.getAttribute('data-room-device-name') || currentName || deviceId;
            const entryId = button.getAttribute('data-room-entry-id') || '';
            // 子设备没有自己的 area_id 时，后端给的是“有效区域”（父设备）；此时
            // 默认选中“继承”而不是把父区域显式写到子设备上，避免一次空保存改变
            // HA 的继承关系。显式区域/主设备仍按当前 area_id 预选。
            let selected = inherited ? '' : currentArea;
            if (!inherited && !selected && currentName) {
                const matched = areas.filter(function (item) { return item.name === currentName; })[0];
                if (matched) selected = matched.area_id;
            }
            const optionsHtml = areas.map(function (item) {
                return '<option value="' + escapeHtml(item.area_id) + '">' + escapeHtml(item.name) + '</option>';
            }).join('');
            _roomPickerCtx = {
                deviceId: deviceId,
                entryId: entryId,
                kind: kind,
                name: deviceName,
                inherited: inherited,
            };
            _roomPickerOpener = button;
            _roomPickerBusy = false;
            const old = document.getElementById('roomPickerRoot');
            if (old && old.parentNode) old.parentNode.removeChild(old);
            const root = document.createElement('div');
            root.id = 'roomPickerRoot';
            root.className = 'sheet-root is-open';
            root.innerHTML = '<div class="sheet-mask" onclick="closeRoomPicker()"></div>' +
                '<div class="sheet-panel" role="dialog" aria-modal="true" aria-labelledby="roomPickerTitle">' +
                    '<div class="sheet-head"><div class="sheet-head-main">' +
                        '<div class="sheet-title" id="roomPickerTitle">设置房间</div>' +
                        '<div class="sheet-sub">' + escapeHtml(deviceName) + ' · 选择在 Home Assistant 中的房间</div>' +
                    '</div><button class="sheet-close" type="button" onclick="closeRoomPicker()" aria-label="关闭">✕</button></div>' +
                    '<div class="sheet-sec">' +
                        '<div class="sheet-sec-title">房间位置</div>' +
                        '<select id="roomPickerSelect" class="oc-select room-picker-select" aria-label="房间位置">' +
                            '<option value="">' + (inherited ? '跟随父设备（继承）' : '未分配（不设房间）') + '</option>' + optionsHtml +
                        '</select>' +
                        '<p class="sheet-tip">房间来自 Home Assistant 的「区域」。' +
                            (inherited ? '当前房间来自父设备；选择「跟随父设备（继承）」不会把父区域写成子设备自己的房间。' : '') +
                            '如需新建或重命名房间，请到 HA 设置 → 区域。</p>' +
                        '<div id="roomPickerError" class="oc-warn" hidden></div>' +
                    '</div>' +
                    '<div class="sheet-actions">' +
                        '<button class="btn btn-slate btn-sm" type="button" onclick="closeRoomPicker()">取消</button>' +
                        '<button class="btn btn-primary btn-sm" type="button" id="roomPickerSave" onclick="confirmRoomPicker()">保存房间</button>' +
                    '</div>' +
                '</div>';
            document.body.appendChild(root);
            document.body.classList.add('sheet-locked');
            const select = document.getElementById('roomPickerSelect');
            if (select) {
                select.value = selected || '';
                try { select.focus(); } catch (e) { /* 老浏览器忽略 */ }
            }
        }

        async function confirmRoomPicker() {
            if (_roomPickerBusy || !_roomPickerCtx) return;
            const select = document.getElementById('roomPickerSelect');
            if (!select) return;
            const save = document.getElementById('roomPickerSave');
            const error = document.getElementById('roomPickerError');
            const ctx = _roomPickerCtx;
            const chosen = String(select.value || '');
            const areaName = chosen
                ? String((select.options[select.selectedIndex] || {}).textContent || chosen)
                : '';
            _roomPickerBusy = true;
            if (save) save.disabled = true;
            select.disabled = true;
            if (error) error.hidden = true;
            try {
                await haCallService('window_controller_gateway', 'set_device_area', {
                    device_id: ctx.deviceId,
                    area_id: chosen || null,
                });
            } catch (e) {
                _roomPickerBusy = false;
                if (save) save.disabled = false;
                select.disabled = false;
                const msg = (e && e.message) || String(e);
                if (error) {
                    error.hidden = false;
                    error.textContent = '设置房间失败：' + msg;
                }
                showToast('设置房间失败: ' + msg, 'err');
                return;
            }
            _roomPickerBusy = false;
            closeRoomPicker(true);
            showToast(chosen ? ('已设置房间：' + areaName)
                : (ctx.inherited ? '已保持跟随父设备区域' : '已取消房间分配'), 'ok');
            if (ctx.kind === 'gateway') {
                if (_drawerDevId === ctx.deviceId) closeDeviceSettings();
                if (ctx.entryId) {
                    await loadGatewayDevices(
                        ctx.entryId, GATEWAY_SN_BY_ENTRY[ctx.entryId] || '');
                }
            } else {
                await loadHaDevices();
            }
        }

        // v1.6.3：删除 transferDevice/refreshDevices 死代码——
        // 二者无任何调用点（页面无按钮），且字段有误：transfer_device 服务
        // 参数为 new_gateway_sn（services.yaml），旧代码发 target_gateway_sn；
        // refresh_devices 需要必填 device_id，旧代码发空 payload 必然 400。
        // 需要该功能时按正确字段重新接线，勿直接恢复旧实现。

        async function controlDevice(deviceId, command, entryId, value) {
            if (command === 'remove' && !confirm('确定要删除该子设备吗？\n将移除该设备在 HA 中的全部实体。')) return;
            showToast('正在发送命令: ' + command + '...', 'warn');
            try {
                // v1.6.3：删除无用的全量 /states 拉取——本函数只按 devices API
                // 的实体列表定位；旧实现拉回后从未使用，且 !ok 抛错会拦死控制
                const devResp = await haApi('/window_controller_gateway/devices?config_entry_id=' + entryId);
                if (!devResp.ok) throw new Error('HA API ' + devResp.status);
                const devices = await devResp.json();
                const dev = devices.find(d => d.id === deviceId);
                // 2026-08-28 修复：用 API 返回的精确实体列表按 unique_id 锚点查找，
                // 不再用 SN 后 6 位模糊匹配 entity_id（设备名只有后 4 位，模糊匹配必然失败）。
                const coverEntity = findEntityByUniqueId(dev, 'cover', 'cover');
                if (command === 'open' || command === 'close' || command === 'stop') {
                    if (!coverEntity) {
                        showToast('未找到设备 cover 实体', 'warn');
                    } else {
                        let service = '';
                        if (command === 'open') service = 'open_cover';
                        else if (command === 'close') service = 'close_cover';
                        else if (command === 'stop') service = 'stop_cover';
                        const r = await haApi('/services/cover/' + service, 'POST', { entity_id: coverEntity.entity_id });
                        if (!r.ok) throw new Error(await haErrDetail(r));
                        showToast('命令已发送: ' + command, 'ok');
                    }
                } else if (command === 'a') {
                    // 内倒（toggle）：与 wind_lock 相同模式，按 button 实体 unique_id 后缀 _a 查找
                    const btnEntity = findEntityByUniqueId(dev, 'button', 'a');
                    if (btnEntity) {
                        const r = await haApi('/services/button/press', 'POST', { entity_id: btnEntity.entity_id });
                        if (!r.ok) throw new Error(await haErrDetail(r));
                        showToast('内倒命令已发送', 'ok');
                    } else {
                        showToast('未找到内倒按钮实体', 'warn');
                    }
                } else if (command === 'wind_lock_tilt' || command === 'wind_lock_flat') {
                    const btnSuffix = command === 'wind_lock_tilt' ? 'wind_lock_tilt' : 'wind_lock_flat';
                    const btnEntity = findEntityByUniqueId(dev, 'button', btnSuffix);
                    if (btnEntity) {
                        const r = await haApi('/services/button/press', 'POST', { entity_id: btnEntity.entity_id });
                        if (!r.ok) throw new Error(await haErrDetail(r));
                        // v1.9.9：**成功之后**才记账。放在 press 之前会让失败的下发
                        // 也改掉高亮——用户看到"已切换"却发现窗没动，比没有高亮更坏。
                        // 也只记这一台（deviceId 为键），别台的窗不受影响。
                        WIND_LOCK_MEMO[deviceId] = command === 'wind_lock_tilt' ? 'tilt' : 'flat';
                        // 记下"这笔下发针对的是哪一版真值"与成功时刻：真值版本
                        // 没变且未超过 WIND_LOCK_ACK_TTL_MS 时本次高亮压过旧
                        // 真值；真值一变或超时则最新真值优先，旧记忆不会永久盖住它。
                        const _ctxAtCmd = DEVICE_CTX[deviceId];
                        WIND_LOCK_ACK_REV[deviceId] = _ctxAtCmd
                            && typeof _ctxAtCmd.truthRev === 'number' ? _ctxAtCmd.truthRev : null;
                        WIND_LOCK_ACK_AT[deviceId] = Date.now();
                        // v2.0.10（审计 Q-11）：抽屉开着时按钮就在眼前——不重渲染
                        // 会出现"toast 说已切到平开、内倒仍高亮"的同屏矛盾。
                        if (_drawerDevId === deviceId) renderDeviceSettings();
                        // 海天活水：模式切换即时同步卡内「会打开的窗」（内倒↔平开）
                        syncWindowVisual(deviceId);
                        showToast('模式切换: ' + (command === 'wind_lock_tilt' ? '内倒' : '平开'), 'ok');
                    } else {
                        showToast('未找到模式按钮实体', 'warn');
                    }
                } else if (command === 'set_speed' || command === 'set_strength') {
                    const numSuffix = command === 'set_speed' ? 'speed' : 'strength';
                    const numEntity = findEntityByUniqueId(dev, 'number', numSuffix);
                    if (numEntity) {
                        const numVal = parseFloat(value);
                        if (isNaN(numVal)) throw new Error('无效数值: ' + value);
                        const r = await haApi('/services/number/set_value', 'POST', { entity_id: numEntity.entity_id, value: numVal });
                        if (!r.ok) throw new Error(await haErrDetail(r));
                        showToast((command === 'set_speed' ? '速度' : '力度') + '设置: ' + value, 'ok');
                    } else {
                        showToast('未找到' + (command === 'set_speed' ? '速度' : '力度') + '实体', 'warn');
                    }
                } else if (command === 'remove') {
                    // 删除按钮实体挂在网关设备下（不在子设备实体列表），
                    // 用 findRemoveButtonEntity 在整个设备列表中按 unique_id 锚点查找
                    const btnEntity = findRemoveButtonEntity(dev, devices);
                    if (btnEntity) {
                        const r = await haApi('/services/button/press', 'POST', { entity_id: btnEntity.entity_id });
                        if (!r.ok) throw new Error(await haErrDetail(r));
                        // v2.0.10（审计 Q-11）：设备随即消失，抽屉不关会停在
                        // 空壳、body 仍被锁滚。与改名同口径：成功即关。
                        closeDeviceSettings();
                        showToast('删除命令已发送', 'ok');
                    } else {
                        showToast('未找到删除按钮实体', 'warn');
                    }
                } else {
                    showToast('未知命令: ' + command, 'warn');
                }
                // v2.0.2 ①：命令已下发 ⇒ 开落定期快刷窗口（删除不算——设备
                // 接下来要消失，没有行程值得看）。窗口内每 2s 取一次位置，
                // 行程走完自动停摆。
                if (command !== 'remove') armSettleWindow(entryId);
                // v1.7.5：控制后走静默更新，理由同状态检查（手机端闪一下修复）；
                // 设备集合若有增删，updateGatewayDevices 内部自动升级完整重建
                setTimeout(() => updateGatewayDevices(entryId, GATEWAY_SN_BY_ENTRY[entryId] || ''), 2000);
            } catch (e) {
                showToast('控制失败: ' + e.message, 'err');
                // 速度/力度等滑杆在失败时同样停在乐观值；强制读一次真值。
                updateGatewayDevices(entryId,
                    (typeof GATEWAY_SN_BY_ENTRY !== 'undefined' && GATEWAY_SN_BY_ENTRY[entryId]) || '',
                    true);
            }
        }

        async function controlDevicePosition(deviceId, position, entryId) {
            try {
                // v1.6.3：钳制 0-100 并拒绝 NaN（服务 schema 范围 0-100，越界会被 400 拒绝）
                const pos = Math.round(Number(position));
                if (!Number.isFinite(pos) || pos < 0 || pos > 100) {
                    showToast('无效位置: ' + position, 'err');
                    return;
                }
                // v1.6.3：删除无用的全量 /states 拉取（同上，仅用 devices API 实体列表）
                const devResp = await haApi('/window_controller_gateway/devices?config_entry_id=' + entryId);
                if (!devResp.ok) throw new Error('HA API ' + devResp.status);
                const devices = await devResp.json();
                const dev = devices.find(d => d.id === deviceId);
                // 2026-08-28 修复：精确查找 cover 实体（仅作存在性判断，
                // 实际服务为 window_controller_gateway.set_position）
                const coverEntity = findEntityByUniqueId(dev, 'cover', 'cover');
                if (coverEntity) {
                    // v1.7.33（全量审计）：能力前置判——从 HA states 读 cover 的
                    // attributes.position_capable（后端服务侧已同批加闸，这里把
                    // 失败提前到点击时，省一次必然 500 的往返并给出可读原因）。
                    // 读失败按放行处理，最终仍由服务侧闸兜底。
                    try {
                        const stResp = await haApi('/states/' + encodeURIComponent(coverEntity.entity_id));
                        if (stResp.ok) {
                            const st = await stResp.json();
                            const cap = st && st.attributes && st.attributes.position_capable;
                            if (cap === false) {
                                showToast('该机型不支持百分比定位', 'warn');
                                return;
                            }
                        }
                    } catch (capErr) { /* 能力探测失败不阻断：服务侧闸为准 */ }
                    // 实际服务为 window_controller_gateway.set_position：
                    // 字段 device_id（设备注册表ID）+ position
                    const r = await haApi('/services/window_controller_gateway/set_position', 'POST', {
                        device_id: deviceId, position: pos
                    });
                    if (!r.ok) {
                        // v1.7.33 立的是"失败要带出服务端原因"这条纪律；2026-10-26 把它
                        // 收进公用 `haErrDetail`（原先这臂吃 text()、控制类各臂只报状态码，
                        // 三处三种口径——纪律没错，错在每处各写一份）。
                        throw new Error(await haErrDetail(r));
                    }
                    showToast('位置设置: ' + pos + '%', 'ok');
                    // v2.0.2 ①：本函数此前**一次刷新都没有**——下发位置后
                    // 页面要等 30s 那一格才动，而行程只要 10~15s ⇒ 用户盯着
                    // 一个不动的滑块。与 controlDevice 同一扇落定期窗口。
                    armSettleWindow(entryId);
                } else {
                    showToast('未找到设备 cover 实体', 'warn');
                }
            } catch (e) {
                showToast('位置设置失败: ' + e.message, 'err');
                // v2.0.10（审计 Q-11）：失败必须回滚乐观显示——补一次读取，
                // 让滑块/大号数字回到服务端真值，而不是等 30s 轮询。
                // force 忽略"滑块仍聚焦"的交互保护，否则桌面端回滚正好
                // 被 activeElement 挡住，页面一直显示失败值。
                updateGatewayDevices(entryId,
                    (typeof GATEWAY_SN_BY_ENTRY !== 'undefined' && GATEWAY_SN_BY_ENTRY[entryId]) || '',
                    true);
            }
        }

        // ========== 设备设置抽屉（v1.9.9 用户令） ==========
        // 用户 2026-11-16 原话：「这个界面中的速度、力度和模式选择在手机上经常
        // 容易误操作，是否可以在"改名"按钮左侧新增一个"设置"按钮…有个对应设备的
        // 弹出框中来设置"速度、力度和模式选择"三个参数？这样以后不容易误操作。」
        //
        // 分层口径（对标米家 / 华为 AI Life / Apple Home 三家的二级设置页）：
        // 卡片＝高频主控（开/关/停/内倒/位置）＋ 只读状态；抽屉＝装完调一次就
        // 不再动的参数（速度/力度/模式）＋ 低频管理动作（改名/移除）。
        //
        // 两条硬约束（不是风格偏好，是浏览器规则）：
        //  ① 抽屉必须是 body 级**单例**，不能塞进 `#dev-*` 里。`.device-item:hover`
        //     带 `transform: translateY(-1px)`，而 transform 会给子元素造新的
        //     position:fixed 包含块——抽屉会被锁死在卡片那一小块里（半个面板
        //     跑到视口外）。同理卡片本身也可能在网格里被裁剪。
        //  ② 遮罩只绑 onclick：全仓自 v1.7.22 起禁止劫持 touch/pointer 事件
        //     （误触根因是间距，不是事件），这条约定不因新增抽屉而破例。
        let _drawerDevId = null;
        // v2.5.3（W10）：打开抽屉时的焦点来源（关闭时优先还给它）。
        let _deviceSettingsOpener = null;
        // 上次抽屉渲染时的 wind_lock 真值/有效高亮，以及因用户正在拖动而
        // 挂起、等下一次轮询补画的重画请求（单例抽屉，只跟当前 _drawerDevId）。
        let _drawerRenderedTruth = null;
        let _drawerRenderedMode = null;
        let _drawerRefreshPending = false;

        // 抽屉骨架建一次复用：反复开关不重排整棵子树，也避免多个残留遮罩
        // 叠着（toast 那边踩过同款，见 showToast 的先清后追加）。
        function ensureDeviceDrawer() {
            const existing = document.getElementById('devSettingsRoot');
            if (existing) return existing;
            const root = document.createElement('div');
            root.id = 'devSettingsRoot';
            root.className = 'sheet-root';
            // keydown 只在焦点落在面板内时冒泡到这里——Escape 是桌面端惯例，
            // 手机上另有右上角 ✕ 与点遮罩两条路径。
            root.setAttribute('onkeydown', "if(event.key==='Escape'){closeDeviceSettings()}");
            root.innerHTML = '<div class="sheet-mask" onclick="closeDeviceSettings()"></div>' +
                '<div class="sheet-panel" id="devSettingsPanel" role="dialog" aria-modal="true"' +
                ' aria-labelledby="devSettingsTitle"></div>';
            document.body.appendChild(root);
            return root;
        }

        function openDeviceSettings(devId) {
            // ctx 由 renderDevice 每次渲染时登记。取不到只剩一种可能：卡片被整建
            // 换掉而这条 id 已不存在（设备刚被移除），照实说，别开一张空面板。
            const ctx = DEVICE_CTX[devId];
            if (!ctx) {
                showToast('设备信息已刷新，请再点一次"设置"', 'warn');
                return;
            }
            // 只记同一张卡里的焦点来源（设置按钮/参数摘要行/dblclick 名称时
            // activeElement 可能还停在别的元素上——那就退回旧的"找设置按钮"逻辑）。
            _deviceSettingsOpener = null;
            const activeNow = document.activeElement;
            if (activeNow && activeNow.closest) {
                const activeCard = activeNow.closest('.device-item');
                if (activeCard && activeCard.id === 'dev-' + devId) _deviceSettingsOpener = activeNow;
            }
            _drawerDevId = devId;
            _drawerRefreshPending = false;
            ensureDeviceDrawer();
            renderDeviceSettings();
            const root = document.getElementById('devSettingsRoot');
            if (root) root.className = 'sheet-root is-open';
            // 锁滚动：抽屉开着时底下的卡片列表还能滚，手指一滑就滑到面板外
            document.body.classList.add('sheet-locked');
            // 焦点搬进面板：否则键盘用户按下"设置"后，焦点还停在卡片那颗按钮
            // 上——接着敲 Tab 会一路走到底下被遮住的卡片里，Esc 也不响应
            // （keydown 绑在抽屉根节点上，只接面板内冒泡上来的事件）。
            const btn = document.querySelector('#devSettingsPanel .sheet-close');
            if (btn) btn.focus();
        }

        function closeDeviceSettings() {
            const root = document.getElementById('devSettingsRoot');
            // 只摘 is-open（保留节点与内容），下次打开只是换内容＋加回类名
            if (root) root.className = 'sheet-root';
            document.body.classList.remove('sheet-locked');
            // 焦点还给打开它的那颗"设置"按钮：关掉抽屉后焦点掉到 <body>，
            // 键盘用户就得从头 Tab 一遍才能回到刚才那台设备。
            const cameFrom = _drawerDevId;
            _drawerDevId = null;
            _drawerRefreshPending = false;
            const opener = _deviceSettingsOpener;
            _deviceSettingsOpener = null;
            if (opener && opener.isConnected && opener.focus) {
                // v2.5.3（W10）：优先还给真正的 opener（设置按钮 / 参数摘要行）。
                try { opener.focus({ preventScroll: true }); } catch (e) {
                    try { opener.focus(); } catch (e2) { /* 已不可聚焦 */ }
                }
            } else if (cameFrom) {
                const back = document.querySelector('#dev-' + cameFrom + ' .device-actions .btn');
                if (back) back.focus();
            }
        }

        /** v2.5.3（W10）：Escape 只在某个 sheet 实际打开时生效，不依赖焦点是否还在
         *  dialog 内（焦点被轮询重绘带到 <body> 时根节点上的 onkeydown 收不到冒泡）。
         *  优先级与"同一时刻只会开一个 sheet"的现状一致：详情 → 网关 → 设置抽屉。 */
        function _haEscCloseSheets(event) {
            if (!event || event.key !== 'Escape') return;
            const roomRoot = document.getElementById('roomPickerRoot');
            if (roomRoot && roomRoot.classList.contains('is-open')) {
                closeRoomPicker();
                return;
            }
            const detailRoot = document.getElementById('haDetailRoot');
            if (detailRoot && detailRoot.classList.contains('is-open')) {
                closeHaDetail();
                return;
            }
            const gwRoot = document.getElementById('gwSheetRoot');
            if (gwRoot && gwRoot.classList.contains('is-open')) {
                closeGatewaySheet();
                return;
            }
            const devRoot = document.getElementById('devSettingsRoot');
            if (devRoot && devRoot.classList.contains('is-open')) {
                closeDeviceSettings();
            }
        }

        /* v2.9.9（starsea-20261229 dir-12 海天留白）：网关概览收纳。
           #statusCard 仍是原节点（id/结构/钩子不变），只在首页内绝对定位，
           默认 visibility:hidden / opacity:0 / pointer-events:none；展开时加
           .is-open，由 CSS transition 做弹簧（不用 animation）。外部点击与
           Esc 关闭，切到任何平台页签也关闭，避免回来时残留展开态。 */
        function setGatewayOverview(open) {
            const btn = document.getElementById('gwOverviewBtn');
            const card = document.getElementById('statusCard');
            if (!btn || !card) return;
            const isOpen = !!open;
            btn.setAttribute('aria-expanded', isOpen ? 'true' : 'false');
            btn.setAttribute('title', isOpen ? '收起网关概览' : '展开网关概览');
            card.classList.toggle('is-open', isOpen);
            card.setAttribute('aria-hidden', isOpen ? 'false' : 'true');
            if (!isOpen && card.contains(document.activeElement)) btn.focus();
        }

        function toggleGatewayOverview() {
            const btn = document.getElementById('gwOverviewBtn');
            if (!btn) return;
            setGatewayOverview(btn.getAttribute('aria-expanded') !== 'true');
        }

        // 其它 sheet 打开时，Esc 先交给 _haEscCloseSheets 关它们；下一下再收概览。
        function _gwOverviewSheetOpen() {
            const ids = ['roomPickerRoot', 'haDetailRoot', 'gwSheetRoot', 'devSettingsRoot'];
            for (let i = 0; i < ids.length; i++) {
                const root = document.getElementById(ids[i]);
                if (root && root.classList.contains('is-open')) return true;
            }
            return false;
        }

        function bindGatewayOverview() {
            const btn = document.getElementById('gwOverviewBtn');
            const card = document.getElementById('statusCard');
            if (!btn || !card) return;
            btn.addEventListener('click', function (event) {
                event.stopPropagation();
                toggleGatewayOverview();
            });
            document.addEventListener('click', function (event) {
                if (!card.classList.contains('is-open')) return;
                const target = event.target;
                if (target && (btn.contains(target) || card.contains(target))) return;
                setGatewayOverview(false);
            });
            // capture 阶段：必须在网关/设备 sheet 根节点上的内联 onkeydown 之前
            // 判断「是否有 sheet 打开」——内联处理器会在冒泡到 document 前先
            // 把 sheet 关掉，若这里用冒泡就会误以为没有 sheet 而把概览一起关掉。
            document.addEventListener('keydown', function (event) {
                if (!event || event.key !== 'Escape') return;
                if (!card.classList.contains('is-open')) return;
                if (_gwOverviewSheetOpen()) return;
                setGatewayOverview(false);
            }, true);
            // 平台页签由 huawei-life.js 通过 body.tab-* 切换（首页面板同时隐藏）。
            // 直接观察 body class：无论点击还是键盘 roving 切走，概览都收起。
            if (window.MutationObserver) {
                const observer = new MutationObserver(function () {
                    if (/(^|\s)tab-(huawei|tuya|apple|vivo|weapp)(\s|$)/.test(document.body.className)) {
                        setGatewayOverview(false);
                    }
                });
                observer.observe(document.body, { attributes: true, attributeFilter: ['class'] });
            }
        }

        // 抽屉里的「改名」：renameDevice 成功后 2s 会整卡重建，届时抽屉里挂的还是
        // 旧名字——改完即关，让用户直接看到卡片上的新名字（取消时关掉一张本来
        // 就要退出的面板，代价可忽略；换来的是一份不会自相矛盾的界面）。
        function renameDeviceFromSheet(deviceId, entryId, currentName) {
            closeDeviceSettings();
            renameDevice(deviceId, entryId, currentName);
        }

        // 卡片与抽屉两处作用域取滑块：抽屉打开时元素在面板里，不在 `#dev-*` 内。
        // 先卡片后抽屉——同一条 cls 永远不会同时存在于两处。
        function sliderInScope(devId, cls) {
            const inCard = document.querySelector('#dev-' + devId + ' .' + cls);
            if (inCard) return inCard;
            if (_drawerDevId !== devId) return null;
            return document.querySelector('#devSettingsPanel .' + cls);
        }

        /** v2.5.4 后修（G-4）：当前快照里的开窗模式真值（'tilt' | 'flat' | null）。
         *  cover 的 attributes.wind_lock_mode 自集成 v2.1.1 起真实下发，
         *  0=内倒、1=平开；缺失或 -1/其它值一律 null（不把未知硬说成某一档）。 */
        function windLockTruthOf(devId) {
            const ctx = DEVICE_CTX[devId];
            const states = (ctx && ctx.states) || [];
            const dev = ctx && ctx.dev;
            const coverEntity = dev ? findEntityState(dev, 'cover', 'cover', states) : null;
            const raw = coverEntity && coverEntity.attributes
                ? coverEntity.attributes.wind_lock_mode : undefined;
            if (raw === 0) return 'tilt';
            if (raw === 1) return 'flat';
            return null;
        }

        /** 抽屉是否正被用户操作（输入控件有焦点 / 仍在交互保持窗内）。
         *  prompt/confirm 是原生同步阻塞，轮询回调不可能在弹窗期间执行；
         *  因此不需要（也没有机会）用标志去"保护"弹窗。 */
        function _deviceSettingsDrawerBusy() {
            const panel = document.getElementById('devSettingsPanel');
            if (!panel) return false;
            const active = document.activeElement;
            if (active && panel.contains && panel.contains(active)) {
                const tag = String(active.tagName || '').toUpperCase();
                if (tag === 'INPUT' || tag === 'SELECT' || tag === 'TEXTAREA') return true;
            }
            if (panel.querySelector) {
                const speed = panel.querySelector('.speed-slider');
                const strength = panel.querySelector('.strength-slider');
                const position = panel.querySelector('.drawer-position-slider');
                if ((speed && userInteracting(speed))
                        || (strength && userInteracting(strength))
                        || (position && userInteracting(position))) return true;
            }
            return false;
        }

        function _maybeRefreshDeviceDrawer(devId) {
            if (!_drawerDevId || devId !== _drawerDevId || !_drawerRefreshPending) return;
            if (_deviceSettingsDrawerBusy()) return;   // 挂起，下一次轮询再试
            renderDeviceSettings();
        }

        /** v1.9.9：取该设备当前应高亮的模式（'tilt' | 'flat' | null）。
         *  无真值也无记录（从未按过、页面刚刷新）返回 null —— 调用方按"默认内倒"
         *  处理，并在文案里标明是默认而非实测。
         *  取值顺序：实体真值优先；唯一例外是"本机刚成功下发 + 真值版本没变
         *  + 未超过 ACK TTL"——此时本次记账压过尚未更新的旧真值，避免点完
         *  立刻被旧值翻回去。真值实际改变或超过 WIND_LOCK_ACK_TTL_MS 后，
         *  最新真值无条件胜出；真值缺失/未知时回落到本机最后下发的记忆
         *  （同样受 TTL 约束，过期后回 null 走默认内倒）。 */
        function windLockModeOf(devId) {
            const ctx = DEVICE_CTX[devId];
            // 实体真值源 cover.attributes.wind_lock_mode（0=内倒 1=平开）。
            const truth = windLockTruthOf(devId);
            const memo = WIND_LOCK_MEMO[devId] || null;
            const ackRev = typeof WIND_LOCK_ACK_REV !== 'undefined'
                ? WIND_LOCK_ACK_REV[devId] : undefined;
            const ackAt = typeof WIND_LOCK_ACK_AT !== 'undefined'
                ? WIND_LOCK_ACK_AT[devId] : undefined;
            const ackFresh = typeof ackAt === 'number'
                && (Date.now() - ackAt) < WIND_LOCK_ACK_TTL_MS;
            const optimistic = !!memo && !!ctx && typeof ctx.truthRev === 'number'
                && ackRev === ctx.truthRev && ackFresh;
            if (truth === 'tilt') {
                if (optimistic && memo === 'flat') return memo;
                return 'tilt';
            }
            if (truth === 'flat') {
                if (optimistic && memo === 'tilt') return memo;
                return 'flat';
            }
            // 真值缺失/未知：刚成功下发的记忆同样只在 TTL 内有效；过期后
            // 不再坚持已过期的乐观口径（回 null，由调用方按默认内倒处理）。
            if (memo && typeof ackAt === 'number' && !ackFresh) return null;
            return WIND_LOCK_MEMO[devId] || null;
        }

        /** 海天活水·开窗器签名视觉同步：把当前开度/模式写进卡内「会打开的窗」。
         *  内倒模式窗扇上沿内倾 rotateX、平开模式侧向推开 rotateY，开度驱动角度
         *  （0%=闭合 0°，100%=全开）；透入流光 .win-gap 随开度增亮。transform 是
         *  静态内联值（非 CSS animation），故性能冒烟 animated=0 仍过。
         *  位置真值取卡内大数字 .dev-position-num（轮询/拖动都先写它）；模式取
         *  windLockModeOf（实体真值优先，与抽屉高亮同源）。卡片/窗视觉缺失即静默
         *  跳过——装饰永不反噬功能层。抽屉大窗由 renderDeviceSettings 同口径渲染。 */
        function syncWindowVisual(devId) {
            const card = document.getElementById('dev-' + devId);
            const numEl = card ? card.querySelector('.dev-position-num') : null;
            let pos = numEl ? parseFloat(numEl.textContent) : NaN;
            if (!isFinite(pos) || pos < 0) pos = 0;
            if (pos > 100) pos = 100;
            const mode = (windLockModeOf(devId) === 'flat') ? 'flat' : 'tilt';
            const frac = pos / 100;
            // 把开度/模式写进一个 .win-vis（卡内紧凑窗与抽屉大窗共用同一结构）
            const applyVis = (vis) => {
                if (!vis) return;
                vis.setAttribute('data-win-mode', mode);
                const sash = vis.querySelector('.win-sash');
                const gap = vis.querySelector('.win-gap');
                if (sash) {
                    if (mode === 'flat') {
                        sash.style.transformOrigin = 'left center';
                        sash.style.transform = 'rotateY(' + (-frac * 58).toFixed(1) + 'deg)';
                    } else {
                        sash.style.transformOrigin = 'bottom center';
                        sash.style.transform = 'rotateX(' + (frac * 52).toFixed(1) + 'deg)';
                    }
                }
                if (gap) gap.style.opacity = (frac * 0.9).toFixed(2);
            };
            if (card) applyVis(card.querySelector('.win-vis'));
            // 星辰大海 v2.10：卡片滑杆的已开段（--p）与窗扇、读数共用同一次同步。
            // 只在滑杆 value 与本次同步的位置一致时补画进度；用户正在拖动时
            // value 来自手指、数字/滑杆的回写由既有 userInteracting 守卫拦着，
            // 这里不新增第六个回写守卫，也不会把拇指下的进度拽回去。
            const cardSlider = card ? card.querySelector('.position-slider') : null;
            const sliderPos = (numEl && numEl.textContent.trim() === '--') ? 0 : Math.round(pos);
            if (cardSlider && String(cardSlider.value) === String(sliderPos)) {
                cardSlider.style.setProperty('--p', sliderPos + '%');
            }
            // 抽屉正开着这台：大窗与读数同步（位置真值仍以卡内大数字为准）
            if (_drawerDevId === devId) {
                const panel = document.getElementById('devSettingsPanel');
                if (panel) {
                    applyVis(panel.querySelector('.win-vis'));
                    const hasPos = numEl && numEl.textContent.trim() !== '--';
                    const stageNum = panel.querySelector('.win-stage-num');
                    if (stageNum) {
                        stageNum.innerHTML = escapeHtml(hasPos ? String(Math.round(pos)) : '--') +
                            '<small>' + (hasPos ? '%' : '') + '</small>';
                    }
                    const stageMode = panel.querySelector('.win-stage-mode');
                    if (stageMode) stageMode.textContent = mode === 'flat' ? '平开模式' : '内倒模式';
                    // 宽双栏左窗下方 meta 里的模式词，与胶囊同源刷新；非 5005 无该节点。
                    const metaMode = panel.querySelector('.win-stage-meta-mode');
                    if (metaMode) metaMode.textContent = mode === 'flat' ? '平开' : '内倒';
                    // 右列「位置 / 开度」的大数字与百分比：与左窗同一次刷新写入。
                    const drawerPosNum = panel.querySelector('.drawer-pos-num');
                    if (drawerPosNum) drawerPosNum.textContent = hasPos ? String(Math.round(pos)) : '--';
                    const drawerPosPct = panel.querySelector('.drawer-pos-pct');
                    if (drawerPosPct) drawerPosPct.textContent = hasPos ? '%' : '';
                    // 位置滑杆只在非拖动保护下回写（预览/松手/轮询共用一处真源）。
                    const drawerSlider = panel.querySelector('.drawer-position-slider');
                    if (drawerSlider) {
                        const drawerDragging = Boolean(userInteracting(drawerSlider));
                        if (!drawerDragging) {
                            const sliderPos = hasPos ? Math.round(pos) : 0;
                            setValueIfChanged(drawerSlider, sliderPos);
                            drawerSlider.style.setProperty('--p', sliderPos + '%');
                        }
                    }
                }
            }
        }

        /** 宽双栏右列「位置 / 开度」滑杆（dir-9 新增）。
         *  独立 class `drawer-position-slider`，刻意不叫 position-slider——
         *  卡片主滑块与既有测试/冒烟选择器都按后者定位。oninput 只预览
         *  （previewDrawerPosition：写卡片大数字 + syncWindowVisual），
         *  onchange 才调 controlDevicePosition（松手下发）。
         *  单独成函数是为了让 renderDeviceSettings 在隔离单测里仍能运行：
         *  那边只抽 renderDeviceSettings 本体，不抽这个 helper。 */
        function _drawerPositionSliderHtml(devId, entryId, value) {
            const v = escapeHtml(String(value));
            return '<div class="drawer-pos-control">' +
                '<input type="range" class="drawer-position-slider" aria-label="位置" min="0" max="100" step="1"' +
                ' value="' + v + '" style="--p:' + v + '%"' +
                ' oninput="previewDrawerPosition(this,\'' + jsAttr(devId) + '\')"' +
                ' onchange="controlDevicePosition(\'' + jsAttr(devId) + '\', this.value, \'' + jsAttr(entryId) + '\')">' +
                '<div class="drawer-pos-ticks" aria-hidden="true"><span>0</span><span>100</span></div>' +
                '</div>';
        }

        /** 抽屉位置滑杆拖动预览：只改显示，不下发。
         *  卡片大数字是 syncWindowVisual 的开度真源（轮询也写它），所以先写
         *  卡片大数字（+单位），再让 syncWindowVisual 一次性带动卡片窗、抽屉
         *  大窗、左窗大数字与右列开度读数；滑杆自身在本函数里更新 --p 填充。
         *  这样"只预览"与"轮询回写"共用同一套绘制，不会出现两处各算一份。 */
        function previewDrawerPosition(el, devId) {
            if (!el) return;
            markUserInput(el);
            const n = Math.round(Number(el.value));
            const pos = isFinite(n) ? Math.max(0, Math.min(100, n)) : 0;
            el.style.setProperty('--p', pos + '%');
            const card = document.getElementById('dev-' + devId);
            const cardNum = card ? card.querySelector('.dev-position-num') : null;
            if (cardNum) {
                cardNum.textContent = String(pos);
                const cardUnit = cardNum.nextElementSibling;
                if (cardUnit && cardUnit.classList
                        && cardUnit.classList.contains('dev-position-unit')) {
                    cardUnit.textContent = '%';
                }
            }
            syncWindowVisual(devId);
        }

        function renderDeviceSettings() {
            const panel = document.getElementById('devSettingsPanel');
            const devId = _drawerDevId;
            const ctx = devId ? DEVICE_CTX[devId] : null;
            if (!panel || !ctx) return;
            // 记录本次真正画进 DOM 的真值/有效模式：loadDeviceState 每轮拿来
            // 比对，只有不一致才重画（不因无关字段刷新而打断用户）。
            _drawerRenderedTruth = null;
            _drawerRenderedMode = null;
            _drawerRefreshPending = false;
            const dev = ctx.dev;
            const entryId = ctx.entryId;
            const states = ctx.states || [];
            const devName = ctx.name;
            const sn = deviceSnOf(dev) || '未知';
            const roomLabel = typeof dev.room === 'string' ? dev.room.trim() : '';
            const roomAreaId = typeof dev.area_id === 'string' ? dev.area_id : '';
            // 与 renderDevice 同一判据：只有 5005 机型才有内倒/平开模式按键。
            const supportsWindLock = sn.startsWith('5005');
            const speedEntity = findEntityState(dev, 'number', 'speed', states);
            const strengthEntity = findEntityState(dev, 'number', 'strength', states);
            // 区间与单位仍按实体属性取（set_speed/set_strength 是 0-100 %，但面板
            // 不把"厂商可能改量程"写死在前端；属性缺失才回落 0/100）。
            const speedMin = speedEntity && speedEntity.attributes && speedEntity.attributes.min !== undefined
                ? speedEntity.attributes.min : 0;
            const speedMax = speedEntity && speedEntity.attributes && speedEntity.attributes.max !== undefined
                ? speedEntity.attributes.max : 100;
            const speedUnit = (speedEntity && speedEntity.attributes && speedEntity.attributes.unit_of_measurement) || '';
            const strengthMin = strengthEntity && strengthEntity.attributes && strengthEntity.attributes.min !== undefined
                ? strengthEntity.attributes.min : 0;
            const strengthMax = strengthEntity && strengthEntity.attributes && strengthEntity.attributes.max !== undefined
                ? strengthEntity.attributes.max : 100;
            const strengthUnit = (strengthEntity && strengthEntity.attributes && strengthEntity.attributes.unit_of_measurement) || '';
            // 无实体时给 0 且保持可拖：与 HA 集成一致（number 实体恒存在，
            // 只是首轮可能还没有上报值），不能把"还没上报"画成"不可用"。
            // 越界值钳回区间：实体属性若被改成 0-100 之外的量程，直接把上报值
            // 塞进 input.value 会被浏览器悄悄夹到端点，显示与真值就脱节了。
            const speedVal = clampSliderValue(speedEntity, speedMin, speedMax);
            const strengthVal = clampSliderValue(strengthEntity, strengthMin, strengthMax);

            // ── 宽双栏（dir-9）数据准备 ──
            // 右列标题：绿点只在 status 传感器有新鲜值时报（不知道就不写"在线"）。
            // 机型/模式 meta 与左窗同源；非 5005 不拼"内倒/模式"字样，也不渲染
            // 含 wind_lock 的节点——既有测试按渲染 HTML 断言非 5005 不得出现它。
            const coverEntityD = findEntityState(dev, 'cover', 'cover', states);
            const rawPosD = coverEntityD && coverEntityD.attributes
                ? coverEntityD.attributes.position : undefined;
            const posD = (rawPosD === undefined || rawPosD === null || rawPosD === '') ? null : Number(rawPosD);
            const hasPosD = posD !== null && isFinite(posD);
            const fracD = (posD === null || !isFinite(posD)) ? 0 : Math.max(0, Math.min(100, posD)) / 100;
            const modeD = (supportsWindLock && windLockModeOf(devId) === 'flat') ? 'flat' : 'tilt';
            const sashStyleD = modeD === 'flat'
                ? 'transform-origin:left center;transform:rotateY(' + (-fracD * 58).toFixed(1) + 'deg)'
                : 'transform-origin:bottom center;transform:rotateX(' + (fracD * 52).toFixed(1) + 'deg)';
            const posCapableD = !!(coverEntityD && coverEntityD.attributes
                && coverEntityD.attributes.position_capable);
            const statusEntityD = findEntityState(dev, 'sensor', 'status', states);
            const onlineFreshD = !!(statusEntityD && statusEntityD.state
                && statusEntityD.state !== 'unknown' && statusEntityD.state !== 'unavailable');
            const typeLineD = 'cover · ' + (supportsWindLock ? '5005 · 支持内倒' : '开窗器');
            const metaPartsD = [supportsWindLock ? '5005' : '开窗器'];
            if (supportsWindLock) {
                metaPartsD.push('<span class="win-stage-meta-mode">'
                    + (modeD === 'flat' ? '平开' : '内倒') + '</span>');
            }
            if (onlineFreshD) metaPartsD.push('在线');

            let html = '<div class="sheet-head drawer-head">' +
                '<span class="drawer-dot ' + (onlineFreshD ? 'drawer-dot-on' : 'drawer-dot-idle') + '" aria-hidden="true"></span>' +
                '<div class="sheet-head-main">' +
                '<div class="sheet-title" id="devSettingsTitle">' + escapeHtml(devName) + '</div>' +
                '<div class="sheet-sub drawer-sn">SN: ' + escapeHtml(sn) + '</div>' +
                '<div class="sheet-sub drawer-sub">' + escapeHtml(typeLineD) + '</div></div>' +
                '<button class="sheet-close" type="button" onclick="closeDeviceSettings()" aria-label="关闭">✕</button>' +
                '</div>';

            // ── 左侧大窗：窗 · 实时开度（宽双栏左 44%，通栏高）──
            // 内倒窗扇上沿内倾 rotateX、平开侧向推开 rotateY，仍由 syncWindowVisual
            // 按开度/模式写内联 transform（静态值，非 animation）；这里只烘焙首屏。
            // 窄屏（<1180）桌面专用标题/风注/机型 meta 由 CSS 隐藏，保持原紧凑单列。
            html += '<div class="win-stage">' +
                '<div class="win-title">窗 · 实时开度</div>' +
                (supportsWindLock
                    ? '<div class="win-stage-mode">' + (modeD === 'flat' ? '平开模式' : '内倒模式') + '</div>'
                    : '') +
                '<div class="win-vis" data-win-mode="' + modeD + '" aria-hidden="true">' +
                '<div class="win-frame"></div>' +
                '<div class="win-gap" style="opacity:' + (fracD * 0.9).toFixed(2) + '"></div>' +
                '<div class="win-sash" style="' + sashStyleD + '"><div class="win-handle"></div></div></div>' +
                '<div class="win-stage-read"><div class="win-stage-num">' +
                (hasPosD ? escapeHtml(String(posD)) : '--') +
                '<small>' + (hasPosD ? '%' : '') + '</small></div>' +
                '<div class="win-stage-cap">' + escapeHtml(devName) + '</div>' +
                '<div class="win-stage-meta">' + metaPartsD.join(' · ') + '</div></div>' +
                '<div class="win-breeze">海风随开度流入 · 开度越大流光越亮</div>' +
                '</div>';

            html += '<div class="drawer-body">';

            // ── 运行参数：速度 / 力度 ──
            // 松手才发（onchange），拖动中只更新数字并用 markUserInput 打上交互
            // 凭据——30s 无感刷新因此不会在手指底下把滑块拽回去（v1.7.18 原缺陷）。
            html += '<div class="sheet-sec drawer-sec drawer-params-sec">' +
                '<div class="sheet-sec-title">运行参数</div>' +
                '<div class="slider-group">' +
                '<div class="slider-row"><span class="slider-label">速度</span>' +
                '<input type="range" class="speed-slider" aria-label="速度" min="' + escapeHtml(speedMin) + '" max="' + escapeHtml(speedMax) + '" value="' + escapeHtml(speedVal) + '"' +
                ' oninput="markUserInput(this);this.nextElementSibling.textContent=this.value' + (speedUnit ? '+\'' + jsAttr(speedUnit) + '\'' : '') + '"' +
                ' onchange="controlDevice(\'' + jsAttr(devId) + '\',\'set_speed\',\'' + jsAttr(entryId) + '\', this.value)">' +
                '<span class="slider-value speed-value">' + escapeHtml(paramTextOf(speedEntity)) + '</span></div>' +
                '<div class="slider-row"><span class="slider-label">力度</span>' +
                '<input type="range" class="strength-slider" aria-label="力度" min="' + escapeHtml(strengthMin) + '" max="' + escapeHtml(strengthMax) + '" value="' + escapeHtml(strengthVal) + '"' +
                ' oninput="markUserInput(this);this.nextElementSibling.textContent=this.value' + (strengthUnit ? '+\'' + jsAttr(strengthUnit) + '\'' : '') + '"' +
                ' onchange="controlDevice(\'' + jsAttr(devId) + '\',\'set_strength\',\'' + jsAttr(entryId) + '\', this.value)">' +
                '<span class="slider-value strength-value">' + escapeHtml(paramTextOf(strengthEntity)) + '</span></div>' +
                '</div>' +
                '<div class="sheet-tip">松手即下发；在此处调整，滑动页面时不会误改。</div>' +
                '</div>';

            // ── 开窗模式（仅 5005） ──
            // v1.9.9 用户定案：「只做默认为内开内倒模式，所以默认是内开内倒模式
            // 高亮，后面按下其他的按钮后，对应的模式为高亮」。
            //
            // 模式真值来自 cover.attributes.wind_lock_mode（集成 v2.1.1 起真实
            // 下发），loadDeviceState 每轮写回 DEVICE_CTX；真值变化且抽屉打开时
            // 会重画。wind_lock_tilt / wind_lock_flat 自身是无状态 button，
            // WIND_LOCK_MEMO 只在真值缺失、或刚成功下发而 ctx 还是旧快照时兜底。
            //
            // 没有真值也没有记录时按设备上电默认口径高亮内倒，并**如实标注来源**
            // （"默认" vs "已记录"），不把默认值伪装成读回来的真值。
            if (supportsWindLock) {
                const mode = windLockModeOf(devId);   // 'tilt' | 'flat' | null
                _drawerRenderedTruth = windLockTruthOf(devId);
                _drawerRenderedMode = mode;
                // 无记录 ⇒ 默认内倒（用户定案：设备上电默认内开内倒，故默认高亮内倒）。
                // 注意 null 必须在这里落成 'tilt' 再比高亮——否则「没记录」会渲染成
                // "两颗都不亮"，那是第三种状态，用户读不出当前是哪个。
                const effectiveMode = mode || 'tilt';
                const tiltOn = effectiveMode === 'tilt';
                const flatOn = effectiveMode === 'flat';
                html += '<div class="sheet-sec drawer-sec drawer-mode-sec">' +
                    '<div class="sheet-sec-title">模式</div>' +
                    '<div class="control-row drawer-modes">' +
                    '<button class="btn btn-mode-a btn-sm' + (tiltOn ? ' is-active' : '') + '"' +
                    ' type="button"' +
                    ' aria-pressed="' + (tiltOn ? 'true' : 'false') + '"' +
                    ' onclick="controlDevice(\'' + jsAttr(devId) + '\',\'wind_lock_tilt\',\'' + jsAttr(entryId) + '\')">内倒' +
                    '<small class="drawer-btn-line">wind_lock_tilt · "0"</small></button>' +
                    '<button class="btn btn-mode-b btn-sm' + (flatOn ? ' is-active' : '') + '"' +
                    ' type="button"' +
                    ' aria-pressed="' + (flatOn ? 'true' : 'false') + '"' +
                    ' onclick="controlDevice(\'' + jsAttr(devId) + '\',\'wind_lock_flat\',\'' + jsAttr(entryId) + '\')">平开' +
                    '<small class="drawer-btn-line">wind_lock_flat · "1"</small></button>' +
                    '</div>' +
                    '<div class="sheet-tip">' + (mode ? '已记录的最近一次下发' : '默认内倒（尚未下发过切换）') +
                    '；真实模式以窗体动作为准。</div>' +
                    '</div>';
            } else {
                // 非 5005 不画模式段；仍记录当前取值，避免轮询误判成"需要重画"。
                _drawerRenderedTruth = windLockTruthOf(devId);
                _drawerRenderedMode = windLockModeOf(devId);
            }

            // ── 位置 / 开度（dir-9 新增；桌面右列，窄屏隐藏）──
            // 能力判据与卡片一致：cover.attributes.position_capable 为真才给滑杆。
            // 缺失/未知只说明"位置能力未知"，绝不画一条拖了也发不出去的假滑杆。
            // 滑杆本体走 _drawerPositionSliderHtml（独立 class drawer-position-slider），
            // 隔离单测只抽 renderDeviceSettings 本体时 typeof 判空，不会抛错。
            const posValD = hasPosD ? Math.round(posD) : 0;
            html += '<div class="sheet-sec drawer-sec drawer-position-sec">' +
                '<div class="sheet-sec-title">位置 / 开度</div>' +
                '<div class="drawer-pos-row">' +
                '<div class="drawer-pos-read"><span class="drawer-pos-num">' +
                (hasPosD ? escapeHtml(String(Math.round(posD))) : '--') +
                '</span><small class="drawer-pos-pct">' + (hasPosD ? '%' : '') + '</small></div>' +
                (posCapableD
                    ? (typeof _drawerPositionSliderHtml === 'function'
                        ? _drawerPositionSliderHtml(devId, entryId, posValD)
                        : '')
                    : '<span class="drawer-pos-na">'
                        + (coverEntityD ? '不支持百分比定位' : '位置能力未知') + '</span>') +
                '</div></div>';

            // ── 控制（dir-9 新增；桌面右列，窄屏隐藏）──
            // 线值口径与卡片/后端 const.py 一致：open="100" close="0" stop="101" a="200"。
            // 内倒仅 5005；非 5005 不渲染该键（也不拼 a 命令）。
            html += '<div class="sheet-sec drawer-sec drawer-control-sec">' +
                '<div class="sheet-sec-title">控制</div>' +
                '<div class="drawer-acts">' +
                '<button class="drawer-act drawer-act-open" type="button"' +
                ' onclick="controlDevice(\'' + jsAttr(devId) + '\',\'open\',\'' + jsAttr(entryId) + '\')">开<small>"100"</small></button>' +
                '<button class="drawer-act" type="button"' +
                ' onclick="controlDevice(\'' + jsAttr(devId) + '\',\'close\',\'' + jsAttr(entryId) + '\')">关<small>"0"</small></button>' +
                '<button class="drawer-act" type="button"' +
                ' onclick="controlDevice(\'' + jsAttr(devId) + '\',\'stop\',\'' + jsAttr(entryId) + '\')">停<small>"101"</small></button>' +
                (supportsWindLock
                    ? '<button class="drawer-act drawer-act-tilt" type="button"' +
                      ' onclick="controlDevice(\'' + jsAttr(devId) + '\',\'a\',\'' + jsAttr(entryId) + '\')">内倒<small>a · "200"</small></button>'
                    : '') +
                '</div></div>';

            // ── 设备管理：改名 / 移除 ──
            // 移除放在这里而不是卡片右上角：它与"改名"原本只隔 4px，一次误触就是
            // 整台子设备的实体全灭。破坏性操作必须隔一层，且与主控区分开。
            // 图标直接内联（不引新全局常量）：隔离单测只抽 renderDeviceSettings 时
            // 不会因缺 _svg* 依赖而抛错。
            html += '<div class="sheet-sec drawer-sec drawer-manage-sec">' +
                '<div class="drawer-manage-head">' +
                '<div class="sheet-sec-title">设备管理</div>' +
                '<span class="drawer-room-now">当前房间 · '
                + (roomLabel ? escapeHtml(roomLabel) : '未分配') + '</span></div>' +
                '<div class="sheet-actions drawer-mgmt">' +
                '<button class="btn btn-slate btn-sm drawer-mbtn" type="button" data-room-picker="1" data-room-kind="gateway"' +
                    ' data-room-device-id="' + escapeHtml(String(devId)) + '" data-room-entry-id="' + escapeHtml(String(entryId)) +
                    '" data-room-area-id="' + escapeHtml(roomAreaId) + '" data-room-current-name="' + escapeHtml(roomLabel) +
                    '" data-room-device-name="' + escapeHtml(String(devName)) + '"' +
                    ' onclick="openRoomPickerFromButton(this)">' +
                    '<svg class="drawer-mgmt-ico" viewBox="0 0 24 24" aria-hidden="true">' +
                    '<path d="M12 21s7-6.1 7-11a7 7 0 1 0-14 0c0 4.9 7 11 7 11z"/>' +
                    '<circle cx="12" cy="10" r="2.6"/></svg><span>设置房间</span></button>' +
                '<button class="btn btn-slate btn-sm drawer-mbtn" type="button" onclick="renameDeviceFromSheet(\'' + jsAttr(devId) + '\',\'' + jsAttr(entryId) + '\',\'' + jsAttr(devName) + '\')">' +
                    '<svg class="drawer-mgmt-ico" viewBox="0 0 24 24" aria-hidden="true">' +
                    '<path d="M12 20h9"/><path d="M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4Z"/></svg><span>改名</span></button>' +
                '<button class="btn btn-danger btn-sm drawer-mbtn drawer-mbtn-danger" type="button" onclick="controlDevice(\'' + jsAttr(devId) + '\',\'remove\',\'' + jsAttr(entryId) + '\')">' +
                    '<svg class="drawer-mgmt-ico" viewBox="0 0 24 24" aria-hidden="true">' +
                    '<path d="M3 6h18"/><path d="M8 6V4h8v2"/><path d="M19 6l-1 14H6L5 6"/>' +
                    '<path d="M10 11v6M14 11v6"/></svg><span>移除设备</span></button>' +
                '</div></div>';

            // ── 命令映射注脚（桌面显示、移动端隐藏；非 5005 不拼含 wind_lock 的段）──
            let mapNoteD = '命令映射：位置→<b>set_position</b> · 速度→<b>set_speed</b> · 力度→<b>set_strength</b>';
            if (supportsWindLock) {
                mapNoteD += ' · 内倒→<b>a="200"</b> · 模式→<b>wind_lock_tilt/flat</b>';
            }
            mapNoteD += '（线值均为字符串）<br>设备管理：设置房间→<b>set_device_area</b>' +
                ' · 改名→<b>rename_device</b> · 移除设备→<b>remove</b>';
            html += '<div class="drawer-mapnote">' + mapNoteD + '</div>';

            html += '</div>'; // close .drawer-body

            panel.innerHTML = html;
        }

        // ========== 检查更新 ==========
        // v1.6.4：拆出 fetchLatestRelease() 核心——自动静默检查与手动检查
        // 共用同一数据源逻辑。v1.6.7 起：Gitee+GitHub 双源并集取版本号最大者
        // （不信 /releases/latest 的过期数据；也不单信 Gitee——其 Release 需
        // 手动同步、版本会陈旧），tag 必须匹配 数字.数字[.数字...]，
        // 防 1.6.4-beta 之类后缀让 compareVersions 出 NaN。
        async function fetchLatestRelease() {
            // v1.6.7：双源并集取最大。旧逻辑「Gitee 有数据就只用 Gitee」有洞：
            // gitee Release 并非 CI 自动创建（只有 GitHub 有），gitee 最大版本
            // 会陈旧（2026-08-29 实测停在 1.3.0），把「最新发布版」误判成旧值、
            // 升级徽章永不点亮。现两源都拉、合并取最大版本号，单源失败不互碍。
            // GitHub 先入列：同版本时优先取其条目（html_url 详情页更全）。
            //
            // 2026-12-28 审计 P1-4：「单源失败不互碍」不能变成「单源陈旧也当真」。
            // 逐源记录 ok/error/latestVersion，并返回完整度（失败/空数据/版本不
            // 一致）；是否敢说「已是最新」由调用方结合 CURRENT_VERSION 判定。
            // 本函数保持纯数据层，不引用 CURRENT_VERSION。
            const all = [];
            const sourceNames = ['github', 'gitee'];
            const sources = {
                github: { ok: false, error: null, latestVersion: null },
                gitee: { ok: false, error: null, latestVersion: null },
            };
            function noteSource(name, releases) {
                sources[name].ok = true;
                for (const r of releases) {
                    const ver = String((r && r.tag_name) || '').replace(/^v/, '');
                    if (/^\d+(\.\d+)+$/.test(ver)
                            && compareVersions(ver, sources[name].latestVersion || '0.0.0') > 0) {
                        sources[name].latestVersion = ver;
                    }
                }
                all.push.apply(all, releases);
            }
            try {
                const ghResp = await fetchT(INGRESS_BASE + 'api/github/repos/fangwenyi-dev/HJKJ/releases?per_page=100', { cache: 'no-store' }, 20000);
                if (!ghResp.ok) throw new Error('GitHub HTTP ' + ghResp.status);
                const d = await ghResp.json();
                if (!Array.isArray(d)) throw new Error('GitHub 返回数据不是数组');
                noteSource('github', d);
            } catch (e) {
                // GitHub 限流/异常：记录原因；Gitee 仍可独立工作，但完整度会降级。
                sources.github.ok = false;
                sources.github.error = (e && e.message) ? String(e.message) : String(e);
            }
            try {
                // v1.7.31（现场批次）：Gitee API 默认按创建**升序**返回——release
                // 数超过 per_page 后，第一页只有最旧 100 条（0918 实锤：首页最大
                // v1.7.15，人工补齐的 v1.7.25~30 全在窗外），徽章 Gitee 面永远
                // 看不到新版。direction=desc 让最新进第一页（实测首页即 v1.7.30）。
                const giteeResp = await fetchT(INGRESS_BASE + 'api/gitee/repos/fangwenyi-dev/HJKJ/releases?per_page=100&direction=desc', { cache: 'no-store' }, 20000);
                if (!giteeResp.ok) throw new Error('Gitee HTTP ' + giteeResp.status);
                const d = await giteeResp.json();
                if (!Array.isArray(d)) throw new Error('Gitee 返回数据不是数组');
                noteSource('gitee', d);
            } catch (e) {
                // Gitee 网络异常：同样记录，避免把单源结果当成全量事实。
                sources.gitee.ok = false;
                sources.gitee.error = (e && e.message) ? String(e.message) : String(e);
            }
            if (all.length === 0) {
                // 两源都失败/空数组时保持抛错；错误里带上各自原因便于排查。
                const detail = sourceNames.map(function (n) {
                    const s = sources[n];
                    return (n === 'github' ? 'GitHub' : 'Gitee') + ': '
                        + (s.ok ? '无 Release 数据' : (s.error || '不可用'));
                }).join('；');
                throw new Error('更新源不可用（' + detail + '）');
            }
            let latestVersion = '0.0.0';
            let latestRelease = null;
            for (const r of all) {
                const ver = String((r && r.tag_name) || '').replace(/^v/, '');
                if (/^\d+(\.\d+)+$/.test(ver) && compareVersions(ver, latestVersion) > 0) {
                    latestVersion = ver;
                    latestRelease = r;
                }
            }
            if (!latestRelease) throw new Error('未找到任何有效 Release（更新源均无版本号）');
            const unavailable = sourceNames.filter(function (n) { return !sources[n].ok; });
            const empty = sourceNames.filter(function (n) {
                return sources[n].ok && !sources[n].latestVersion;
            });
            const versionMismatch = !!(sources.github.latestVersion
                && sources.gitee.latestVersion
                && compareVersions(sources.github.latestVersion,
                    sources.gitee.latestVersion) !== 0);
            const complete = unavailable.length === 0 && empty.length === 0
                && !versionMismatch;
            return {
                latestVersion,
                latestRelease,
                sources,
                allSourcesOk: unavailable.length === 0,
                unavailable,
                empty,
                versionMismatch,
                complete,
            };
        }

        // 头部「检查更新」按钮徽章：发现新版时变绿 + 右上角圆点。
        // v2.0.10（审计 Q-04）：v2.0.5 起该按钮是 44×44 `.icon-btn`（内含 SVG），
        // 旧实现用 textContent 赋值会**删掉 SVG** 并把文字溢出圆钮压住"刷新"；
        // `.icon-btn` 又覆盖同特异度的 `.btn-success`，绿色也不生效。徽章改为
        // 纯 class + title/aria-label，图标与命中区域保持不变。
        function renderUpdateBadge(latestVersion, meta) {
            const btn = document.getElementById('checkUpdateBtn');
            if (!btn) return;
            const incomplete = !!(meta && meta.complete === false);
            const hasNew = !!(latestVersion
                && compareVersions(latestVersion, CURRENT_VERSION) > 0);
            const hadUpdate = btn.classList.contains('has-update');
            // 2026-12-28 审计 P1-4：不完整检查不得熄灭已有徽章；但完整检查确认
            // 无更新时必须清除。发现更高版本则无论源是否完整都点亮（并标注）。
            const hasUpdate = hasNew || (incomplete && hadUpdate);
            btn.classList.toggle('has-update', hasUpdate);
            btn.classList.remove('btn-primary', 'btn-success');
            if (hasNew) {
                const note = incomplete ? '（部分更新源不可用，版本可能不是最终最新）' : '';
                btn.title = '有可用升级 v' + latestVersion + note + '（点击查看详情与升级引导）';
                btn.setAttribute('aria-label', '有可用升级 v' + latestVersion
                    + (incomplete ? '（部分更新源不可用）' : '') + '，点击查看');
            } else if (hasUpdate) {
                const seen = latestVersion ? '，当前仅见 v' + latestVersion : '';
                const err = meta && meta.error ? '（' + meta.error + '）' : '';
                btn.title = '更新源检查不完整或版本陈旧' + seen + err
                    + '，无法确认最新；保留此前发现的升级提示';
                btn.setAttribute('aria-label', '此前发现可用升级，更新源检查不完整，点击查看');
            } else if (incomplete) {
                const seen = latestVersion ? '，当前仅见 v' + latestVersion : '';
                const err = meta && meta.error ? '（' + meta.error + '）' : '';
                btn.title = '更新源不可用或数据不完整' + seen + err + '，暂无法确认最新版本';
                btn.setAttribute('aria-label', '检查更新（更新源不完整）');
            } else {
                btn.title = '检查更新';
                btn.setAttribute('aria-label', '检查更新');
            }
        }

        // 静默自动检查（init 时一次 + 每 30 分钟一次）：只更新徽章，
        // 不弹卡片不打扰；任何失败仅 console，不污染页面
        async function silentUpdateCheck() {
            // v1.6.9：三重限流（此前 10min×每标签页×双源都打 GitHub，多标签
            // 页逼近匿名 60/h/IP 限流）。① 跨标签页去重——localStorage 时间戳，
            // 5 分钟内其它标签已查过就跳过；② 页面不可见跳过（同 silentRefresh）；
            // ③ 复查间隔 10→30 分钟（升级徽章无需 10 分钟新鲜度）。
            // localStorage 读写包 try/catch：HA ingress 为三方 iframe，
            // 个别浏览器存储策略会直接抛异常，限流优化不能反杀检查本身
            if (document.hidden) return;
            try {
                const last = Number(localStorage.getItem('huijian_last_update_check') || 0);
                if (Date.now() - last < 5 * 60 * 1000) return;
                localStorage.setItem('huijian_last_update_check', String(Date.now()));
            } catch (e) { /* 存储不可用则退化为不去重 */ }
            try {
                const result = await fetchLatestRelease();
                const latestVersion = result.latestVersion;
                // 「完整」还要求可见版本不低于当前版本：两个源都返回陈旧值时，
                // 不能据此确认无更新（审计 P1-4）。
                const behindCurrent = compareVersions(latestVersion, CURRENT_VERSION) < 0;
                renderUpdateBadge(latestVersion, {
                    complete: result.complete !== false && !behindCurrent,
                });
            } catch (e) {
                console.log('自动检查更新失败:', e.message);
                // 失败也保留时间戳，避免限流/断网时其他标签立刻重试放大压力
                // 2026-12-28 审计 P1-4：失败/不完整时保留已有徽章，只把原因写进
                // title；只有完整检查确认无更新才允许熄灭。
                renderUpdateBadge('', { complete: false, error: e.message });
            }
        }

        async function checkForUpdates() {
            const card = document.getElementById('updateCard');
            const content = document.getElementById('updateContent');
            // 2.6.0 起更新卡位于「小程序」页签的 hidden 面板内。页头按钮是
            // 全局入口，先切到该页签，否则结果只会写进不可见的 DOM。
            try {
                if (window.HuaweiLife && typeof window.HuaweiLife.switchTab === 'function') {
                    window.HuaweiLife.switchTab('weapp');
                }
            } catch (e) { /* 切换失败仍尽量展示卡片 */ }
            if (!card || !content) {
                showToast('更新面板暂不可用，请刷新页面后重试', 'err');
                return;
            }
            card.style.display = 'block';
            content.innerHTML = '<div class="loading"><div class="spinner"></div><p>正在检查更新...</p></div>';
            if (card.scrollIntoView) {
                setTimeout(function () {
                    try { card.scrollIntoView({behavior: 'smooth', block: 'nearest'}); }
                    catch (e) { /* 老浏览器无参数形式 */ }
                }, 0);
            }
            try {
                const result = await fetchLatestRelease();
                const latestVersion = result.latestVersion;
                const latestRelease = result.latestRelease;
                const sourceComplete = result.complete !== false;
                const behindCurrent = compareVersions(latestVersion, CURRENT_VERSION) < 0;
                const complete = sourceComplete && !behindCurrent;
                renderUpdateBadge(latestVersion, { complete: complete });
                const hasUpdate = compareVersions(latestVersion, CURRENT_VERSION) > 0;
                const releaseStateEl = document.getElementById('releaseState');
                if (releaseStateEl) {
                    releaseStateEl.textContent = hasUpdate ? ('发现新版本 v' + latestVersion)
                        : (complete ? '已是最新' : '无法确认最新');
                }
                // 2026-12-28 审计 P1-4：手动检查同样给出每个源的成败与版本。
                let sourceDetail = '';
                if (result.sources) {
                    const srcParts = [];
                    const srcOrder = ['github', 'gitee'];
                    for (const name of srcOrder) {
                        const s = result.sources[name];
                        if (!s) continue;
                        const label = name === 'github' ? 'GitHub' : 'Gitee';
                        let stateText;
                        if (!s.ok) {
                            stateText = '不可用' + (s.error ? '（' + s.error + '）' : '');
                        } else if (!s.latestVersion) {
                            stateText = '无有效 Release';
                        } else {
                            stateText = 'v' + s.latestVersion;
                        }
                        srcParts.push(label + ': ' + stateText);
                    }
                    if (srcParts.length) {
                        sourceDetail = '<div class="update-desc" style="margin-top:8px;">更新源状态：' +
                            escapeHtml(srcParts.join(' · ')) + '</div>';
                    }
                }
                if (hasUpdate) {
                    const body = latestRelease.body || '暂无变更日志';
                    const truncatedBody = body.length > 800 ? body.substring(0, 800) + '...' : body;
                    const partialNote = complete ? '' :
                        '<div class="update-desc" style="margin-top:8px;">' +
                        '注意：部分更新源不可用或未返回有效版本，以上为当前可用源中发现的最高版本，可能不是最终最新。</div>';
                    content.innerHTML = '<div class="update-box"><div class="update-info">' +
                        '<div class="update-title">发现新版本 v' + escapeHtml(latestVersion) + '</div>' +
                        '<div class="update-desc">当前版本 v' + escapeHtml(CURRENT_VERSION) + '</div></div>' +
                        '<button class="btn btn-success" onclick="doUpgrade()">去加载项页面更新</button>' +
                        '<a class="btn btn-primary" href="' + safeReleaseUrl(latestRelease.html_url) + '" target="_blank" rel="noopener noreferrer">查看详情</a></div>' +
                        partialNote + sourceDetail +
                        '<div style="margin-top:10px;font-size:12px;color:var(--text-secondary);white-space:pre-wrap;">' + escapeHtml(truncatedBody) + '</div>' +
                        '<div style="margin-top:8px;font-size:12px;color:var(--text-secondary);">' +
                        '提示：Supervisor 安全设计禁止插件通过 API 自我更新（一键升级会返回 403/400）。' +
                        '请使用上方按钮跳转到 Supervisor 加载项页面，以管理员身份点击「更新」。' +
                        '<br>若跳转后提示「App huijian_mqtt_broker does not exist in the store」，' +
                        '说明本加载项已与加载项商店失去关联（安装后被删除仓库，或商店刷新失败——国内网络访问 GitHub 不通时常见）。' +
                        '恢复方法：设置 → 加载项 → 加载项商店 → ⋮ → 仓库，重新添加 ' +
                        'https://github.com/fangwenyi-dev/HJKJ 并更新商店，再回到本页重试。</div>';
                } else if (!complete) {
                    // 单源失败/空数据/版本不一致/更新源陈旧：绝不显示「已是最新」。
                    let reasonParts = [];
                    if (!sourceComplete) {
                        reasonParts.push(result.versionMismatch
                            ? 'GitHub 与 Gitee 返回的版本不一致'
                            : '部分更新源不可用或未返回有效 Release');
                    }
                    if (behindCurrent) {
                        reasonParts.push('更新源版本低于当前 v' + escapeHtml(CURRENT_VERSION) + '，可能陈旧');
                    }
                    const reason = (reasonParts.length ? reasonParts.join('；') + '；' : '') +
                        '当前仅见 v' + escapeHtml(latestVersion) + '，无法确认最新。';
                    content.innerHTML = '<div class="update-box"><div class="update-info">' +
                        '<div class="update-title">⚠ 无法确认最新</div>' +
                        '<div class="update-desc">' + reason + '</div></div></div>' + sourceDetail;
                } else {
                    content.innerHTML = '<div class="update-box update-ok"><div class="update-info">' +
                        '<div class="update-title">✅ 已是最新版本 v' + escapeHtml(CURRENT_VERSION) + '</div>' +
                        '<div class="update-desc">发布源最新版本: v' + escapeHtml(latestVersion) + '</div></div></div>' +
                        sourceDetail;
                }
            } catch (e) {
                const releaseStateEl = document.getElementById('releaseState');
                if (releaseStateEl) releaseStateEl.textContent = '检查失败';
                content.innerHTML = '<div class="update-box update-err"><div class="update-info">' +
                    '<div class="update-title">检查更新失败</div>' +
                    '<div class="update-desc">' + escapeHtml(e.message) + '</div></div></div>';
            }
        }

        // ========== 升级引导（跳转 Supervisor 加载项页面） ==========
        // Supervisor 安全设计（2025 年引入）禁止 add-on 通过 API 更新自己：
        //   - /addons/self/update 与 /store/addons/{slug}/update 均检查 REQUEST_FROM，
        //     插件 token 调自己必然 403（"can't update itself"）；
        //   - hassio.addon_update（HA Core 服务）实测返回 400 空响应（add-on token
        //     调 HA Core 服务 API 权限不足，aiohttp HTTPBadRequest）。
        // 因此"一键升级"在官方设计上不可行，唯一可靠路径是管理员在
        // Supervisor 加载项页面点击「更新」（设置 → 加载项 → 慧尖 LoRa 网关）。
        // 本函数直接跳转到该页面，不再发起注定失败的 API 调用。
        // v1.6.16 补充：新版 Supervisor（App 架构）中，已安装加载项的详情页与
        // 「更新」接口都依赖商店条目（App.app_store = store.get(slug)）；若客户
        // 删除过仓库或商店刷新失败，跳转后会报
        // "App huijian_mqtt_broker does not exist in the store"（StoreAppNotFoundError）。
        // 这不是本插件的 bug，须重新添加仓库并更新商店才能恢复，故在文案中给出指引。
        async function doUpgrade() {
            // v2.1.1（审计 P2-11）：仓库安装的加载项 slug 是
            // f"{sha1(仓库URL)[:8]}_{config.yaml slug}"（见 repository.yaml），
            // 裸 slug 的详情页必然 "does not exist in the store"（CHANGELOG
            // v1.5.x 现场报错原文）。加载项自身拿不到 supervisor 分配的完整
            // slug，因此跳"加载项商店"总入口，由用户点卡片进详情。
            const openAddon = confirm(
                'Supervisor 安全设计禁止插件通过 API 自我更新（一键升级会返回 403/400），\n' +
                '请以管理员身份在 Supervisor 加载项页面点击「更新」。\n\n' +
                '现在为你打开加载项商店？在「慧尖 LoRa 网关」卡片上点「更新」。\n\n' +
                '若打开后提示 "does not exist in the store"：请到 设置→加载项→\n' +
                '加载项商店→⋮→仓库 重新添加插件仓库并更新商店后再试。'
            );
            if (openAddon) {
                // ingress iframe 的 origin 即 HA 前端 origin。总入口不依赖商店
                // 分配的完整 slug，裸 slug 那条路必然 404/“不存在”。
                window.open(window.location.origin + '/hassio/dashboard', '_blank');
            }
        }

        // ========== 工具函数 ==========
        function compareVersions(v1, v2) {
            const parts1 = v1.split('.').map(Number);
            const parts2 = v2.split('.').map(Number);
            for (let i = 0; i < Math.max(parts1.length, parts2.length); i++) {
                const p1 = parts1[i] || 0, p2 = parts2[i] || 0;
                if (p1 > p2) return 1;
                if (p1 < p2) return -1;
            }
            return 0;
        }

        function escapeHtml(text) {
            if (text === null || text === undefined) return '';
            return String(text).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]);
        }

        // ========== 电池电量：电压 → 百分比（v1.9.8 用户令） ==========
        // 用户 2026-11-16 原话：「开窗器子设备现在显示的是电压数值，应该改成百分比。
        // 如 10.5v 对应着 0%，12.6v 以上对应 100%，这样以百分比的形式显示剩余电池
        // 电量，更加容易说明电压状态。」
        // 锚点取自 12V 锂电工作区间（10.5V 空 ↔ 12.6V 满），区间内线性、区间外钳制：
        // 满电继续涓流会到 13V+，欠压可能跌到 10V 以下，两端都必须贴边而不是显示
        // -14% / 119%。
        // 只改**展示口径**：HA 侧的 sensor 实体仍然是电压（device_class=voltage，
        // 诊断/自动化要用伏数），不让一块面板的文案需求去改实体语义。
        const BATTERY_MIN_V = 10.5;
        const BATTERY_MAX_V = 12.6;

        function batteryPercent(voltage) {
            // null/undefined/空串先挡掉：Number(null)===0、Number('')===0，
            // 不挡就会把"没数据"算成 0%（看起来像"电池已耗尽"的告警）。
            if (voltage === null || voltage === undefined || voltage === '') return null;
            const v = Number(voltage);
            // 非数值串（"abc"）→NaN；"1e999"→Infinity（与后端 A-HIGH2 同族输入）。
            // 一律回 null＝"读不到"，绝不拿 NaN 去拼 "NaN%"。
            if (!isFinite(v)) return null;
            const ratio = (v - BATTERY_MIN_V) / (BATTERY_MAX_V - BATTERY_MIN_V);
            return Math.max(0, Math.min(100, Math.round(ratio * 100)));
        }

        // 面板唯一展示出口：电池实体优先，读不到才回落到 cover 的 voltage 属性。
        // 两条路径都必须过换算——否则"兜底那半条"会把原始伏数漏回用户眼前。
        function batteryTextOf(batteryEntity, coverEntity) {
            let raw = null;
            if (batteryEntity && batteryEntity.state &&
                    batteryEntity.state !== 'unknown' && batteryEntity.state !== 'unavailable') {
                raw = batteryEntity.state;
            } else if (coverEntity && coverEntity.attributes &&
                    coverEntity.attributes.voltage !== undefined) {
                raw = coverEntity.attributes.voltage;
            }
            const pct = batteryPercent(raw);
            return pct === null ? '' : '电量: ' + pct + '%';
        }

        // ========== 速度/力度回显（v1.9.9） ==========
        // 卡片摘要行与设置抽屉共用同一处出口，避免"卡片显示 45%、抽屉显示 45"
        // 这类两处各拼一次的老毛病（batteryTextOf 就是为同一理由抽出来的）。
        // 读不到就回 '--'：绝不把 unknown/unavailable 原样摆到用户面前。
        function paramTextOf(numberEntity) {
            if (!numberEntity || !numberEntity.state ||
                    numberEntity.state === 'unknown' || numberEntity.state === 'unavailable') {
                return '--';
            }
    const unit = (numberEntity.attributes && numberEntity.attributes.unit_of_measurement) || '';
    // 星辰大海 v2.10.2：HA 的 number 实体常把 99 上报为 "99.0"；卡片摘要按
    // 设计稿显示整数档位（99% / 35%），非整数（如 12.5）原样保留。
    const raw = String(numberEntity.state).trim();
    const pretty = /^-?\d+\.0+$/.test(raw) ? String(Number(raw)) : raw;
    return pretty + unit;
        }

        // 滑块初值：读不到就落区间起点（number 实体恒存在、只是首轮可能还没
        // 上报），读得到则钳进 [min, max]。
        // 必须挡 null/'' —— Number(null)===0、Number('')===0，不挡就会把
        // "没数据"画成量程起点，看起来像"速度被调成了 0"（batteryPercent 同款坑）。
        function clampSliderValue(numberEntity, min, max) {
            const lo = Number(min);
            const hi = Number(max);
            const loOk = Number.isFinite(lo) ? lo : 0;
            const hiOk = Number.isFinite(hi) ? hi : 100;
            if (!numberEntity || !numberEntity.state ||
                    numberEntity.state === 'unknown' || numberEntity.state === 'unavailable') {
                return loOk;
            }
            const v = Number(numberEntity.state);
            if (!Number.isFinite(v)) return loOk;
            return Math.max(loOk, Math.min(hiOk, v));
        }

        // ========== 实体精确定位（2026-08-28 修复） ==========
        // 背景：Web UI 之前用设备 SN 后 6 位模糊匹配 entity_id，但设备显示名
        // 只含 SN 后 4 位（"开窗器 1207-0603 (#01)"），HA 生成的 entity_id
        // 里没有后 6 位 → 永远匹配不上 → "未找到设备 cover 实体"。
        // 现在 API（/window_controller_gateway/devices）为每个设备返回精确实体
        // 列表（entity_id/domain/unique_id），这里按 unique_id 精确查找：
        //   unique_id 格式：{gateway_sn}_{device_sn}_{suffix}
        // 用 device_sn（设备 SN）做唯一锚点匹配，天然精确、无前缀歧义。
        // 从 HA 设备 identifiers 中取本集成的 SN（v1.6.3）：
        // identifiers 是 (config_entry 命名空间, 值) 的集合，顺序不保证且可能
        // 含其它命名空间（如 mqtt 发现条目的 (DOMAIN, topic) 形式），
        // 取 identifiers[0] 是位置假设——必须按本集成 DOMAIN 匹配。
        function deviceSnOf(dev) {
            if (!dev || !Array.isArray(dev.identifiers)) return null;
            for (const ident of dev.identifiers) {
                if (Array.isArray(ident) && ident.length > 1 && ident[0] === DOMAIN) return ident[1];
            }
            return null;
        }

        function findEntityByUniqueId(dev, domain, suffix) {
            if (!dev || !dev.entities || !dev.entities.length) return null;
            const deviceSn = deviceSnOf(dev);
            if (!deviceSn) return null;
            // 常规实体 unique_id 为 {gw}_{device_sn}_{suffix}，锚点 _ {device_sn} _ {suffix}。
            // 删除按钮 special：unique_id 为 {gw}_remove_{device_sn}（remove 在 device_sn 前，
            // gateway.py:228），锚点应为 _remove_ {device_sn}——2026-08-28 修复。
            const anchors = [
                '_' + deviceSn + '_' + suffix,   // 常规布局
                '_' + suffix + '_' + deviceSn,   // 删除按钮布局（{gw}_remove_{sn}）
            ];
            for (const e of dev.entities) {
                if (e.domain !== domain || !e.unique_id) continue;
                if (anchors.some(a => e.unique_id.endsWith(a))) return e;
            }
            return null;
        }


        // 删除按钮实体特殊归属：GatewayDeviceRemoveButton.device_info 用网关 SN
        // （gateway.py identifiers={(DOMAIN, gateway_sn)}），实体挂在网关设备下，
        // 不在子设备 dev.entities 里。v1.5.5 起 remove 分支只在子设备实体列表中
        // 按 unique_id 查找，导致恒报"未找到删除按钮实体"（v1.5.9 双锚点仍未
        // 跳出子设备实体列表，方向不对）。
        // 修复：先按常规路径在子设备实体列表中找（兼容未来实体归属调整），
        // 找不到时用目标子设备 SN 构造 _remove_{sn} 锚点（删除按钮 unique_id
        // 固定为 {gw}_remove_{sn}，gateway.py:228），在 API 返回的整个设备列表
        // （网关 parent + 子设备）中搜索——一定能命中网关设备下的删除按钮。
        function findRemoveButtonEntity(dev, devices) {
            const direct = findEntityByUniqueId(dev, 'button', 'remove');
            if (direct) return direct;
            const deviceSn = deviceSnOf(dev);
            if (!deviceSn || !devices || !devices.length) return null;
            const anchor = '_remove_' + deviceSn;
            for (const d of devices) {
                if (!d || !d.entities) continue;
                const hit = d.entities.find(e =>
                    e.domain === 'button' && e.unique_id && e.unique_id.endsWith(anchor)
                );
                if (hit) return hit;
            }
            return null;
        }

        // 按 unique_id 锚点找到实体，再返回其 state 对象
        // （含 entity_id/state/attributes，供渲染与控制使用）。
        // v2.0.4：集成侧把 state/attributes 并进了 /devices 的 entities；
        // 有 `state` 键（新集成）就直接用，缺键（老集成/老缓存）才回退
        // 到全量 /states 数组。`state` 键恒存在（无状态为 null）＝能力标记。
        function payloadHasStates(devices) {
            return Array.isArray(devices) && devices.some(d =>
                Array.isArray(d && d.entities) && d.entities.some(e =>
                    e && Object.prototype.hasOwnProperty.call(e, 'state')));
        }

        function findEntityState(dev, domain, suffix, states) {
            const ent = findEntityByUniqueId(dev, domain, suffix);
            if (!ent || !ent.entity_id) return null;
            if (Object.prototype.hasOwnProperty.call(ent, 'state')) {
                if (ent.state === null || ent.state === undefined) return null;
                return {
                    entity_id: ent.entity_id,
                    state: ent.state,
                    attributes: ent.attributes || {},
                };
            }
            return (states || []).find(s => s.entity_id === ent.entity_id) || null;
        }

        // HTML 解析器会在 JS 编译前解码 &#39;，实体转义保护不了单引号包裹的 onclick/onchange 参数，需额外转义
        function jsQuote(v) {
            // v1.7.12（第 6 轮审计 L-9）：补行终止符转义——设备名可含 \n/\r，
            // HTML 属性会把换行折叠成空格导致 onclick 实参与原值静默不一致；
            // \u2028/\u2029 是 JS 行终止符，出现在单引号串内直接 SyntaxError
            // 整条 onclick 失效。转义在反斜杠之后（顺序不可颠倒）。
            return String(v == null ? '' : v)
                .replace(/\\/g, '\\\\')
                .replace(/'/g, "\\'")
                .replace(/\r/g, '\\r')
                .replace(/\n/g, '\\n')
                .replace(/\u2028/g, '\\u2028')
                .replace(/\u2029/g, '\\u2029');
        }

        // onclick/onchange 等事件属性的正确转义顺序（v1.6.3 修复）：
        // 必须先 jsQuote（JS 层转义单引号）再 escapeHtml（HTML 属性层）。
        // 反序（jsQuote(escapeHtml(x))）时 `'` 已变成 `&#39;`，jsQuote 找不到
        // 裸引号可转义，而浏览器解析属性时会把 `&#39;` 还原成 `'` 再交给 JS 引擎
        // ——单引号字符串被闭合，用户可控值（设备昵称可重命名）可注入任意 JS。
        // 仅限事件属性；文本节点仍然只用 escapeHtml。
        function jsAttr(v) {
            return escapeHtml(jsQuote(v));
        }

        // v1.7.33：Release 链接协议白名单——escapeHtml 只挡引号逃逸，挡不住
        // `javascript:`/`data:` 协议（上游被劫持/镜像源被投毒时点击即同源执行）。
        // 非 https 的 github/gitee 地址一律不渲染为可点链接。
        function safeReleaseUrl(url) {
            const s = String(url == null ? '' : url);
            if (/^https:\/\/(github\.com|gitee\.com)\//.test(s)) return escapeHtml(s);
            return '#';
        }

        function showToast(message, type) {
            // v1.7.12（第 6 轮审计 M-3）：toast 是 fixed 定位互叠——3s 窗口内
            // 连续两个 toast（配对失败紧跟 rename 失败等）文字完全重叠不可读。
            // 先摘旧再上新（只可能少见 3s 前的旧提示，语义无损失），
            // 同文案 2s 内去重防连点刷屏。
            const now = Date.now();
            const last = showToast._last;
            if (last && last.msg === message && last.type === (type || 'ok')
                    && now - last.at < 2000) return;
            showToast._last = { msg: message, type: type || 'ok', at: now };
            document.querySelectorAll('.toast').forEach(el => el.remove());
            const toast = document.createElement('div');
            const toastType = type || 'ok';
            toast.className = 'toast toast-' + toastType;
            // 2026-12-28 审计 P3：toast 必须进入无障碍 live region；错误用
            // alert/assertive 立刻播报，其余用 status/polite，整体原子播报。
            toast.setAttribute('role', toastType === 'err' ? 'alert' : 'status');
            toast.setAttribute('aria-live', toastType === 'err' ? 'assertive' : 'polite');
            toast.setAttribute('aria-atomic', 'true');
            toast.textContent = message;
            document.body.appendChild(toast);
            setTimeout(() => {
                toast.style.opacity = '0';
                toast.style.transition = 'opacity 0.3s';
                setTimeout(() => toast.remove(), 300);
            }, 3000);
        }

        // ========== v2.11.0 星辰大海明暗主题（深夜星海 / 晨海） ==========
        // 只切视觉：根节点 data-theme 驱动 sea/starsea 覆盖层，主题偏好写
        // localStorage。默认深夜星海；存储不可用（隐私模式/被禁用）时静默回退，
        // 不影响控制。
        const THEME_STORAGE_KEY = 'huijian-theme';
        function currentTheme() {
            return (document.documentElement && document.documentElement.getAttribute('data-theme') === 'light')
                ? 'light' : 'dark';
        }
        function syncThemeUi(theme) {
            const next = theme === 'light' ? 'light' : 'dark';
            if (document.documentElement) document.documentElement.setAttribute('data-theme', next);
            const btn = document.getElementById('themeToggle');
            if (btn) {
                btn.setAttribute('aria-checked', next === 'dark' ? 'true' : 'false');
                btn.setAttribute('title', next === 'dark'
                    ? '当前：深夜星海 · 点击切换到晨海'
                    : '当前：晨海 · 点击切换到深夜星海');
            }
            const meta = document.querySelector('meta[name="theme-color"]');
            if (meta) meta.setAttribute('content', next === 'dark' ? '#040916' : '#eef6fc');
        }
        function applyTheme(theme, persist) {
            const next = theme === 'light' ? 'light' : 'dark';
            syncThemeUi(next);
            if (persist) {
                try { window.localStorage.setItem(THEME_STORAGE_KEY, next); } catch (e) { /* 存储不可用时仅本次生效 */ }
            }
        }
        function toggleTheme() {
            applyTheme(currentTheme() === 'dark' ? 'light' : 'dark', true);
        }
        function initTheme() {
            let saved = null;
            try { saved = window.localStorage.getItem(THEME_STORAGE_KEY); } catch (e) { saved = null; }
            syncThemeUi((saved === 'light' || saved === 'dark') ? saved : currentTheme());
            const btn = document.getElementById('themeToggle');
            if (btn) btn.addEventListener('click', toggleTheme);
            window.addEventListener('storage', function (ev) {
                if (ev && ev.key === THEME_STORAGE_KEY) syncThemeUi(ev.newValue);
            });
        }

        // ========== 启动 ==========
        bindRoomControls();
        bindHaControls();
        bindGatewayOverview();
        initTheme();
        // v2.5.3（W10）：document 级 Escape 收口（只在 sheet 打开时生效）。
        document.addEventListener('keydown', _haEscCloseSheets);
        init();
        // 定时无感刷新：只更新状态值，不重建 DOM，避免页面闪烁。
        // v1.6.3：页面不可见（后台标签/手机锁屏内嵌页）时跳过——
        // 每轮每个网关各拉一次全量 /states，隐藏页轮询纯耗 Home Assistant 资源
        // v2.4.6：每 N 轮补一次**全量目录**刷新。silentRefresh 只更新状态值、
        // 不重建集合，所以"HA 里新建设备 / 新加区域"永远不会自己出现（用户点报）。
        // loadHaDevices 内部有 sig 去重：集合没变时只更新内存、不重绘 DOM，
        // 因此这次补刷在不增删设备时几乎零开销。
        let _haOverviewTick = 0;
        setInterval(() => {
            if (document.hidden) return;
            silentRefresh();
            _haOverviewTick = (_haOverviewTick + 1) % 2;   // 每 2 轮 ≈ 60s
            if (_haOverviewTick === 0 && typeof loadHaDevices === 'function') {
                loadHaDevices();
            }
        }, 30000);
        // v2.0.2 ③（用户 2026-11-20 令：修「从后台标签切回来没有立即刷新」）：
        // 后台标签被跳过的那几轮不会自己补上——切回来的第一眼是"上次数分钟前
        // 的快照"，而它看起来和实时数据一模一样。这里在切回/重新聚焦时补一轮，
        // 并把「更新于 hh:mm」先摆出来（kickOnReturn 内部先 renderSyncTip 再刷）。
        // visibilitychange 与 focus 常成对到达，去重交给 kickOnReturn 里的
        // _lastKickAt 窗口，不在这里判——否则又得维护两套布尔。
        document.addEventListener('visibilitychange', kickOnReturn);
        window.addEventListener('focus', kickOnReturn);

/* v2.0.9：滚动期间给 body 挂 is-scrolling，让装饰动画（流星/星点闪烁）暂停，
   减少滚动时的合成器压力；松手 160ms 后恢复。passive 监听、只加一个 class，
   不触碰布局，不会引发 thrash。 */
(function () {
    let t = null;
    window.addEventListener('scroll', function () {
        if (!document.body.classList.contains('is-scrolling')) {
            document.body.classList.add('is-scrolling');
        }
        clearTimeout(t);
        t = setTimeout(function () {
            document.body.classList.remove('is-scrolling');
        }, 160);
    }, { passive: true });
})();
