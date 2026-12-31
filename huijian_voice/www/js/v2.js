(function () {
    "use strict";

    // ── 7 个页签把原来的区段收拢；大模型与本地语音模型分成两页，音乐单独一页 ──
    var TOP_GROUPS = {
        overview: ["tab-status"],
        voice: ["tab-voice"],
        models: ["tab-settings", "tab-models", "tab-debug"],
        backend: ["tab-backend"],
        scenes: ["tab-scenes"],
        music: ["tab-music"],
        devices: ["tab-ota", "tab-pair", "tab-system"]
    };
    var topTabs = Array.prototype.slice.call(document.querySelectorAll(".v2-top-tabs .top-tab[data-v2-tab]"));
    var currentTab = "overview";

    function toast(message) {
        var el = document.getElementById("toast");
        if (!el) return;
        el.textContent = message;
        el.classList.add("show");
        // 与 index.html 内联 toast 共用同一 setTimeout 句柄，连续 toast 不会提前隐藏。
        clearTimeout(el._hideTimer);
        el._hideTimer = setTimeout(function () { el.classList.remove("show"); }, 2600);
    }

    function ingressUrl(path) {
        var base = window.location.pathname.replace(/\/[^/]*$/, "/");
        return base + String(path || "").replace(/^\//, "");
    }

    function resolveInitialTab() {
        try {
            var q = new URLSearchParams(window.location.search || "").get("tab");
            var aliases = {
                overview: "overview", status: "overview",
                voice: "voice", native: "voice", mobile: "voice",
                // 旧的 ?tab=engine / #engine 书签平移到拆分后的「语音模型」；
                // 想直达大模型后端用 ?tab=backend 或 #backend。不能丢掉旧链接。
                engine: "models", settings: "models", model: "models",
                models: "models", debug: "models",
                backend: "backend", llm: "backend",
                scenes: "scenes",
                music: "music", ma: "music", music_assistant: "music",
                devices: "devices", ota: "devices", pair: "devices", system: "devices"
            };
            if (q && TOP_GROUPS[q]) return q;
            if (q && aliases[q]) return aliases[q];
            var hash = String(window.location.hash || "").replace(/^#/, "");
            if (aliases[hash]) return aliases[hash];
        } catch (error) { /* 老浏览器/异常 URL 结构：回到默认页签 */ }
        return "overview";
    }

    async function fetchJson(path, options) {
        var opts = Object.assign({ credentials: "same-origin" }, options || {});
        var r = await fetch(ingressUrl(path), opts);
        var ctype = (r.headers.get("content-type") || "").toLowerCase();
        if (ctype.indexOf("json") >= 0) {
            var body = await r.json().catch(function () { return {}; });
            if (!r.ok) throw new Error(body.message || body.error || ("HTTP " + r.status));
            return body;
        }
        if (!r.ok) throw new Error("HTTP " + r.status);
        return r;
    }

    function postJson(path, body) {
        return fetchJson(path, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(body || {})
        });
    }

    // ── 顶部页签 ─────────────────────────────────────────────────
    // 设置表单只在首次进入 / 显式刷新时载入；页签往返只切换显示，不得重拉覆盖未保存编辑。
    var settingsLoaded = false;
    var settingsSnapshot = null;

    function settingsReady() {
        return !!(settingsLoaded && settingsSnapshot);
    }

    // 初始禁用保存按钮，只有设置快照真正加载成功（settingsLoaded && settingsSnapshot）
    // 后才启用；保存失败/被 W-2 守卫丢弃时保持禁用，切页重进会重新 loadSettingsOnce。
    function syncSaveButtonsReady() {
        if (typeof document === "undefined" || !document.getElementById) return;
        var ready = settingsReady();
        ["saveBtn", "saveMusicBtn"].forEach(function (id) {
            var btn = document.getElementById(id);
            if (!btn) return;
            if (!ready) { btn.disabled = true; return; }
            // 正在提交（aria-busy）时不得被就绪同步提前解锁。
            if (btn.getAttribute && btn.getAttribute("aria-busy") === "true") return;
            btn.disabled = false;
        });
    }

    function rememberSettings(settings) {
        if (settings && typeof settings === "object") {
            settingsLoaded = true;
            settingsSnapshot = settings;
            syncSaveButtonsReady();
        }
        return settings;
    }

    function loadSettingsOnce() {
        if (settingsLoaded) return Promise.resolve(settingsSnapshot);
        if (typeof window.loadSettings !== "function") return Promise.resolve(null);
        return Promise.resolve(window.loadSettings()).then(rememberSettings);
    }

    function setTopTab(name) {
        if (!TOP_GROUPS[name]) return;
        var alreadyActive = currentTab === name;
        currentTab = name;
        document.body.setAttribute("data-v2-top-tab", name);
        topTabs.forEach(function (btn) {
            var on = btn.getAttribute("data-v2-tab") === name;
            btn.setAttribute("aria-selected", on ? "true" : "false");
            btn.tabIndex = on ? 0 : -1;
            if (on && btn.scrollIntoView) {
                try {
                    btn.scrollIntoView({ block: "nearest", inline: "center" });
                } catch (error) { /* 老浏览器不支持 options：当前页签仍已选中 */ }
            }
        });
        var visible = TOP_GROUPS[name] || [];
        Array.prototype.forEach.call(document.querySelectorAll("main > section"), function (section) {
            section.classList.toggle("on", visible.indexOf(section.id) !== -1);
        });
        // 重复点击当前页签：只保持选中，不重载设置/模型/场景（旧形态会静默清空未保存编辑）。
        if (alreadyActive) return;
        if (name !== "models" && typeof window.stopModelAutoRefresh === "function") {
            window.stopModelAutoRefresh();
        }
        if (name === "overview") {
            if (typeof window.refreshStatus === "function") window.refreshStatus();
        } else if (name === "models") {
            loadSettingsOnce().catch(function (e) {
                toast("读取设置失败：" + (e && e.message ? e.message : "请稍后重试"));
            });
            if (typeof window.loadModels === "function") window.loadModels();
        } else if (name === "backend") {
            ensureBackendLoaded();
        } else if (name === "scenes") {
            if (typeof window.loadScenes === "function") window.loadScenes();
            if (typeof window.loadAutomations === "function") window.loadAutomations();
        } else if (name === "music") {
            loadSettingsOnce().catch(function (e) {
                toast("读取设置失败：" + (e && e.message ? e.message : "请稍后重试"));
            });
            if (typeof window.refreshMusicTab === "function") window.refreshMusicTab();
        } else if (name === "devices") {
            loadSettingsOnce().catch(function (e) {
                toast("读取设置失败：" + e.message);
            });
            if (typeof window.loadOta === "function") window.loadOta();
            if (typeof window.loadEndpoints === "function") window.loadEndpoints();
        } else if (name === "voice") {
            // 原生 Assist 指南是静态设置页：不加载模型、不请求麦克风。
        }
    }

    function ensureBackendLoaded() {
        if (!managerEl()) return;
        if (manager.loaded && settingsLoaded) return;
        var rev0 = manager.settingsRev;
        loadSettingsOnce().then(function (settings) {
            if (manager.settingsRev !== rev0) {
                // 载入期间用户已开始编辑/自动保存，旧快照已被 loadSettings 丢弃。
                // W-2：等在途保存结束后重取一次，保证档案最终加载（不覆盖已保存的开关）。
                scheduleBackendReload();
                return;
            }
            if (settings) {
                // 复用 loadSettings 的同一份 settings，避免进入后端页发两次 GET。
                refreshManager(settings);
            } else if (!manager.loaded) {
                refreshManager();
            }
        }).catch(function (e) {
            toast("读取设置失败：" + (e && e.message ? e.message : "请稍后重试"));
        });
    }

    // W-2：旧 GET 快照因版本前进被丢弃后，等自动保存/管理页保存在途结束再重取一次。
    // 只排程一个重试，避免叠加；用户持续编辑时每次重试都会再次按版本守卫丢弃，
    // 直到编辑停止才真正落盘，不会用旧快照覆盖未保存编辑。
    var backendReloadTimer = null;
    function scheduleBackendReload() {
        if (backendReloadTimer) return;
        backendReloadTimer = setInterval(function () {
            if (manager.autosavePending > 0 || manager.busy) return;   // 仍在途，继续等
            clearInterval(backendReloadTimer);
            backendReloadTimer = null;
            ensureBackendLoaded();
        }, 200);
    }

    function initTopTabs() {
        if (!topTabs.length) return;
        topTabs.forEach(function (btn, index) {
            btn.addEventListener("click", function () {
                setTopTab(btn.getAttribute("data-v2-tab"));
            });
            btn.addEventListener("keydown", function (event) {
                if (event.key !== "ArrowRight" && event.key !== "ArrowLeft") return;
                event.preventDefault();
                var next = topTabs[(index + (event.key === "ArrowRight" ? 1 : -1) + topTabs.length) % topTabs.length];
                next.focus();
                next.click();
            });
        });
    }

    function initGoto() {
        document.addEventListener("click", function (event) {
            var target = event.target && event.target.closest
                ? event.target.closest("[data-v2-goto]") : null;
            if (!target) return;
            var name = target.getAttribute("data-v2-goto");
            if (!TOP_GROUPS[name]) return;
            event.preventDefault();
            setTopTab(name);
            try {
                window.scrollTo({ top: 0, behavior: "smooth" });
            } catch (error) { /* 老浏览器无平滑滚动：切换页签本身已成功 */ }
        });
    }

    // ── 整理旧设置卡片：音乐/安全进「设备与设置」，LLM 旧字段折叠成兼容层 ──
    function prepareLegacyDom() {
        var main = document.querySelector("main");
        var settings = document.getElementById("tab-settings");
        if (!main || !settings) return;

        var cards = Array.prototype.slice.call(settings.querySelectorAll(":scope > .card"));
        var musicCard = cards.find(function (card) {
            var h = card.querySelector("h3");
            return h && /^音乐（语音点歌/.test(h.textContent.trim());
        });
        var securityCard = cards.find(function (card) {
            var h = card.querySelector("h3");
            return h && /^安全与省电/.test(h.textContent.trim());
        });
        if (musicCard || securityCard) {
            var system = document.createElement("section");
            system.id = "tab-system";
            system.className = "v2-system";
            if (musicCard) system.appendChild(musicCard);
            if (securityCard) system.appendChild(securityCard);
            main.appendChild(system);
        }

        // 旧单套 LLM 字段保留（脚本/测试仍依赖这些 ID），但在视觉上收进折叠层。
        // 卡片本体已在「大模型后端」页，这里只折叠字段，不再跨页搬动卡片。
        var legacyCard = document.getElementById("cardLlmLegacy")
            || (document.getElementById("llm_enabled")
                && document.getElementById("llm_enabled").closest(".card"));
        if (legacyCard) {
            var baseRow = document.getElementById("llm_base") && document.getElementById("llm_base").closest(".hj-row");
            var presetRow = document.getElementById("llm_preset") && document.getElementById("llm_preset").closest(".hj-row");
            var presetHint = document.getElementById("llm_preset_hint");
            if (baseRow && presetRow && baseRow.parentNode) {
                var details = document.createElement("details");
                details.className = "v2-legacy-details";
                var summary = document.createElement("summary");
                summary.textContent = "旧版单套字段（与当前方案的 Base URL / 模型同步；日常请用下方多后端档案）";
                var anchor = baseRow.nextSibling;
                baseRow.parentNode.insertBefore(details, anchor);
                details.appendChild(summary);
                details.appendChild(presetRow);
                if (presetHint) details.appendChild(presetHint);
                details.appendChild(baseRow);
            }
        }
    }

    // ── 多后端档案与 ICL ─────────────────────────────────────────
    var fallbackBackends = [
        { id: "openai_chat", label: "OpenAI 兼容 · Chat Completions", default_base_url: "", requires_base_url: true },
        { id: "ollama", label: "Ollama · 本地", default_base_url: "http://127.0.0.1:11434/v1", requires_base_url: false },
        { id: "llama_cpp", label: "llama.cpp server · 本地", default_base_url: "http://127.0.0.1:8080/v1", requires_base_url: false },
        { id: "openai_responses", label: "OpenAI · Responses API", default_base_url: "https://api.openai.com/v1", requires_base_url: false },
        { id: "anthropic", label: "Anthropic · Messages API", default_base_url: "https://api.anthropic.com", requires_base_url: false }
    ];
    var manager = {
        loaded: false,
        optionsLoaded: false,
        optionsLoading: false,
        profiles: [],
        active: "",
        chain: [],
        selectedId: "",
        backends: fallbackBackends.slice(),
        builtins: [],
        iclEnabled: true,
        iclExamples: "",
        busy: false,
        // dirty：本地已改但还没落盘；局部保存必须保留另一区块的未保存编辑。
        editorDirty: false,
        iclDirty: false,
        // 本地编辑/自动保存版本号：异步 GET 返回时版本变了就丢弃旧快照（M8/M9）。
        settingsRev: 0,
        // v3.0.6：区分“legacy 表单未保存编辑”与“管理器自动保存/后端编辑”。
        // 前者可按字段保留后应用快照，后者仍必须丢弃并重取（管理器状态不能被旧值覆盖）。
        settingsLegacyRev: 0,
        settingsManagerRev: 0,
        autosavePending: 0,
        // 测试连接绑定到具体档案；切档时 abort 并清空结果（L4）。
        testTicket: 0,
        testActive: false,
        testController: null
    };

    function bumpSettingsRev(kind) {
        manager.settingsRev += 1;
        if (kind === "legacy") manager.settingsLegacyRev += 1;
        else manager.settingsManagerRev += 1;
    }

    // 供 index.html 的 loadSettings 查询：自动保存/管理页保存在途时不得用旧 GET 快照覆盖。
    window.v2SettingsBusy = function () {
        return manager.autosavePending > 0 || manager.busy;
    };

    // 设置面板保存按钮（#saveBtn / #saveMusicBtn）与音乐设置的统一就绪判据。
    window.v2SettingsReady = function () {
        return settingsReady();
    };

    // index.html 的 loadSettings 成功应用后同步一份快照：除 v2 页签外，旧入口直接
    // 调 loadSettings 时也要解锁保存按钮，并保持 settingsLoaded/settingsSnapshot 一致。
    window.v2OnSettingsLoaded = function (settings) {
        return rememberSettings(settings);
    };

    // W-2：只读设置版本访问器。loadSettings 在请求起点捕获它，慢 GET 返回时
    // 若版本已前进（用户已编辑/自动保存）则整份丢弃旧快照，避免把刚保存的开关翻回旧值。
    window.v2SettingsRev = function () {
        return manager.settingsRev;
    };
    window.v2SettingsLegacyRev = function () {
        return manager.settingsLegacyRev;
    };
    window.v2SettingsManagerRev = function () {
        return manager.settingsManagerRev;
    };

    var presetDefaults = {
        llama_cpp: {
            name: "本地 llama.cpp", backend: "llama_cpp",
            base_url: "http://127.0.0.1:8080/v1", model: "", api_key: ""
        },
        openai_responses: {
            name: "OpenAI Responses", backend: "openai_responses",
            base_url: "https://api.openai.com/v1", model: "", api_key: ""
        },
        anthropic: {
            name: "Anthropic Messages", backend: "anthropic",
            base_url: "https://api.anthropic.com", model: "", api_key: ""
        },
        openai_chat: {
            name: "OpenAI 兼容", backend: "openai_chat",
            base_url: "", model: "", api_key: ""
        },
        ollama: {
            name: "本地 Ollama", backend: "ollama",
            base_url: "http://127.0.0.1:11434/v1", model: "", api_key: ""
        }
    };

    function el(id) { return document.getElementById(id); }
    function managerEl() { return el("v2LlmManager"); }
    function byId(list, id) {
        return (list || []).find(function (p) { return p && p.id === id; });
    }
    function chainIds() {
        return Array.isArray(manager.chain) ? manager.chain : [];
    }
    function chainIndexOf(id) {
        return chainIds().indexOf(id);
    }
    function normalizeChain(raw, active, profiles) {
        var ids = (profiles || []).map(function (p) { return p && p.id; }).filter(Boolean);
        var out = [];
        (Array.isArray(raw) ? raw : []).forEach(function (id) {
            if (typeof id === "string" && ids.indexOf(id) >= 0 && out.indexOf(id) < 0) out.push(id);
        });
        if (!out.length) {
            var first = ids.indexOf(active) >= 0 ? active : (ids[0] || "");
            if (first) out = [first];
        }
        return out;
    }
    function syncActiveFromChain() {
        manager.chain = chainIds().filter(function (id) { return !!byId(manager.profiles, id); });
        if (!manager.chain.length && manager.profiles.length) {
            var fallback = byId(manager.profiles, manager.active)
                ? manager.active : manager.profiles[0].id;
            manager.chain = [fallback];
        }
        manager.active = manager.chain[0] || "";
    }
    function selectedProfile() {
        return byId(manager.profiles, manager.selectedId) || null;
    }
    function backendInfo(id) {
        return manager.backends.find(function (b) { return b.id === id; }) || null;
    }
    function backendLabel(id) {
        var b = backendInfo(id);
        return b ? b.label : (id || "openai_chat");
    }
    function clone(v) {
        return JSON.parse(JSON.stringify(v));
    }

    function buildManager() {
        if (el("v2LlmManager")) return;
        var legacyCard = document.getElementById("llm_enabled") && document.getElementById("llm_enabled").closest(".card");
        var backend = document.getElementById("tab-backend");
        var settings = document.getElementById("tab-settings");
        if (!legacyCard || !(backend || settings)) return;
        var card = document.createElement("div");
        card.className = "card v2-llm-mgr";
        card.id = "v2LlmManager";
        card.innerHTML = [
            '<div class="v2-llm-head">',
            '  <div><h3>多后端档案与 ICL</h3>',
            '  <p>每套后端独立保存协议、Base URL、模型与 API Key，可分别编辑。把多套档案加入“兜底调用链”后，会按顺序自动尝试：第一顺位失败且尚未输出内容时，立刻换下一套；其它档案不会丢。大模型兜底的启用与流式开关在「大模型兜底」卡片。</p></div>',
            '  <div class="v2-llm-head-actions">',
            '    <span class="v2-pill" id="v2LlmCount">0 套</span>',
            '    <button type="button" class="v2-btn ghost" id="v2LlmRefresh">刷新</button>',
            '    <button type="button" class="v2-btn ghost" id="v2LlmAdd">添加后端</button>',
            '  </div>',
            '</div>',
            '<div class="v2-chain" aria-label="当前兜底调用链">',
            '  <div class="v2-chain-head"><div><h4>当前兜底调用链</h4>',
            '    <p>本地理解始终先跑；只有本地未命中才进入语言模型。链上按 1 → 2 → 3 的顺序尝试，当前第一顺位就是正在使用的主方案。</p></div>',
            '    <span class="v2-pill" id="v2LlmChainCount">0 套在链上</span></div>',
            '  <div class="v2-chain-row" id="v2LlmChainRow"></div>',
            '</div>',
            '<div class="v2-llm-layout">',
            '  <div class="v2-profile-list" id="v2LlmList" role="listbox" aria-label="语言模型后端档案"></div>',
            '  <div class="v2-profile-editor">',
            '    <div class="v2-editor-head"><div><h4 id="v2LlmNameTitle">选择一个后端</h4><p id="v2LlmSub"></p></div><span class="v2-pill" id="v2LlmActiveBadge"></span></div>',
            '    <div class="v2-form-grid">',
            '      <label class="v2-field"><span>档案名</span><input class="v2-input" id="v2LlmNameInput" type="text" autocomplete="off"></label>',
            '      <label class="v2-field"><span>接口协议</span><select class="v2-input" id="v2LlmBackend"></select></label>',
            '      <label class="v2-field full"><span>Base URL</span><input class="v2-input" id="v2LlmBase" type="url" spellcheck="false"></label>',
            '      <label class="v2-field"><span>模型</span><input class="v2-input" id="v2LlmModel" type="text" spellcheck="false"></label>',
            '      <label class="v2-field"><span>API Key</span><input class="v2-input" id="v2LlmKey" type="password" autocomplete="off"></label>',
            '    </div>',
            '    <p class="v2-test-line" id="v2LlmTestLine"></p>',
            '    <div class="v2-chain-editor">',
            '      <span class="v2-chain-editor-label">兜底调用链</span>',
            '      <button type="button" class="v2-btn ghost" id="v2LlmChainToggle">加入兜底链</button>',
            '      <button type="button" class="v2-btn ghost" id="v2LlmMoveUp">上移</button>',
            '      <button type="button" class="v2-btn ghost" id="v2LlmMoveDown">下移</button>',
            '      <span class="v2-hint">顺序修改会立即保存；移出后档案仍保留</span>',
            '    </div>',
            '    <div class="v2-editor-actions">',
            '      <button type="button" class="v2-btn ghost" id="v2LlmTest">测试连接</button>',
            '      <button type="button" class="v2-btn danger" id="v2LlmDelete">删除</button>',
            '      <span class="v2-spacer"></span>',
            '      <button type="button" class="v2-btn ghost" id="v2LlmActivate">设为第一顺位</button>',
            '      <button type="button" class="v2-btn primary" id="v2LlmSave">保存档案</button>',
            '    </div>',
            '  </div>',
            '</div>',
            '<details class="v2-icl-details">',
            '  <summary class="v2-icl-summary"><span><b>ICL 示例与自定义</b><small id="v2IclSummary">高级设置</small></span><span class="v2-disclosure" aria-hidden="true"></span></summary>',
            '  <div class="v2-icl">',
            '  <div class="v2-icl-head">',
            '    <label class="v2-switch"><input type="checkbox" id="v2IclEnabled"><span class="v2-switch-track"></span><span>随大模型兜底请求附带</span></label>',
            '  </div>',
            '  <p class="v2-icl-intro">内置示例教模型怎样把中文口语映射到工具调用；自定义示例追加在内置示例之后。只影响大模型兜底，本地规则命中时不会附带这些示例。</p>',
            '  <div class="v2-icl-list" id="v2IclList"></div>',
            '  <label class="v2-field"><span>自定义示例（可选，纯文本）</span><textarea class="v2-input" id="v2IclText" placeholder="用户说：… → 应当如何理解 / 调用哪个工具"></textarea></label>',
            '  <div class="v2-icl-save"><button class="v2-btn primary" id="v2IclSave" type="button">保存 ICL 设置</button><button class="v2-btn ghost" id="v2LlmRefresh2" type="button">刷新</button></div>',
            '  </div>',
            '</details>'
        ].join("\n");
        // 档案与 ICL 只放在「大模型后端」：紧接大模型兜底卡片，模型页不再
        // 承载这块长内容。旧 DOM 兼容回落到设置区（无 tab-backend 时）。
        var insertAfter = legacyCard;
        insertAfter.parentNode.insertBefore(card, insertAfter.nextSibling);

        var saveBar = document.createElement("div");
        saveBar.className = "v2-engine-save";
        saveBar.innerHTML = '<button type="button" class="v2-btn primary" id="v2EngineSave">保存设置</button><span class="v2-hint">本页字段改完点这里保存；大模型开关改动即自动保存，后端档案请点“保存档案”</span>';
        // 保存条挂在 .page 而不是某个被隐藏的 section：拆页后它要同时在
        // 「语音模型」与「大模型后端」上固定可见，且仍驱动同一份保存。
        (document.querySelector(".page") || settings).appendChild(saveBar);

        // 添加后端弹窗（静态预设；选完只创建草稿，真正落盘由“保存档案”完成）
        var modal = document.createElement("div");
        modal.className = "v2-modal-backdrop";
        modal.id = "v2LlmAddModal";
        modal.hidden = true;
        modal.innerHTML = [
            '<div class="v2-modal" role="dialog" aria-modal="true" aria-labelledby="v2LlmAddTitle">',
            '  <div class="v2-modal-head"><div><h3 id="v2LlmAddTitle">添加语言模型后端</h3><p>先选一个协议预设；添到列表后仍可修改名称、地址、模型与 Key，稍后统一保存。</p></div>',
            '    <button type="button" class="v2-modal-close" id="v2LlmAddClose" aria-label="关闭">×</button></div>',
            '  <div class="v2-preset-grid">',
            '    <button type="button" class="v2-preset" data-v2-preset="llama_cpp"><b>llama.cpp 预设</b><small>本地服务 · OpenAI Chat Completions · 免 Key</small></button>',
            '    <button type="button" class="v2-preset" data-v2-preset="openai_responses"><b>OpenAI Responses</b><small>Responses API 适配器</small></button>',
            '    <button type="button" class="v2-preset" data-v2-preset="anthropic"><b>Anthropic Messages</b><small>Messages API 适配器</small></button>',
            '    <button type="button" class="v2-preset" data-v2-preset="openai_chat"><b>OpenAI 兼容</b><small>Chat Completions · 通用自定义端点</small></button>',
            '    <button type="button" class="v2-preset" data-v2-preset="ollama"><b>本地 Ollama</b><small>本机 OpenAI 兼容端点</small></button>',
            '  </div>',
            '  <p class="v2-modal-note">llama.cpp server 使用 OpenAI Chat Completions 格式，通常不需要 API Key；Responses 与 Anthropic Messages 走各自的原生请求和流式事件解析。</p>',
            '</div>'
        ].join("\n");
        card.appendChild(modal);

        bindManager();
    }

    function renderBackendOptions() {
        var select = el("v2LlmBackend");
        if (!select) return;
        var current = select.value;
        select.innerHTML = "";
        manager.backends.forEach(function (b) {
            var o = document.createElement("option");
            o.value = b.id;
            o.textContent = b.label || b.id;
            select.appendChild(o);
        });
        if (current) select.value = current;
    }

    function updateBackendHint() {
        var select = el("v2LlmBackend");
        var base = el("v2LlmBase");
        if (!select) return;
        var info = backendInfo(select.value);
        if (base) {
            base.placeholder = (info && info.default_base_url) || (select.value === "openai_chat" ? "https://…/v1" : "");
        }
        var p = selectedProfile();
        if (p && el("v2LlmTestLine")) {
            var bits = [];
            if (select.value === "llama_cpp") bits.push("本地 llama.cpp server，通常免 Key");
            else if (select.value === "ollama") bits.push("本机 Ollama，通常免 Key");
            else if (select.value === "openai_responses") bits.push("Responses API");
            else if (select.value === "anthropic") bits.push("Anthropic Messages API");
            else bits.push("OpenAI 兼容 Chat Completions");
            var old = el("v2LlmTestLine");
            if (!old.classList.contains("ok") && !old.classList.contains("bad")) old.textContent = bits.join(" · ");
        }
    }

    function renderChain() {
        var row = el("v2LlmChainRow");
        if (!row) return;
        var chain = chainIds();
        if (el("v2LlmChainCount")) el("v2LlmChainCount").textContent = chain.length + " 套在链上";
        row.innerHTML = "";
        if (!chain.length) {
            var empty = document.createElement("span");
            empty.className = "v2-chain-empty";
            empty.textContent = "调用链为空：至少把一套后端加入兜底链。";
            row.appendChild(empty);
            return;
        }
        var start = document.createElement("div");
        start.className = "v2-chain-start";
        start.innerHTML = "<b>本地规则</b><small>本地未命中才进入大模型</small>";
        row.appendChild(start);
        var firstArrow = document.createElement("span");
        firstArrow.className = "v2-chain-arrow";
        firstArrow.setAttribute("aria-hidden", "true");
        firstArrow.textContent = "→";
        row.appendChild(firstArrow);
        chain.forEach(function (id, idx) {
            var p = byId(manager.profiles, id);
            if (!p) return;
            var node = document.createElement("button");
            node.type = "button";
            node.className = "v2-chain-node" + (p.id === manager.selectedId ? " selected" : "");
            node.setAttribute("data-v2-chain-id", p.id);
            node.setAttribute("aria-label", "兜底顺位 " + (idx + 1) + "：" + (p.name || p.id) + "，点击查看");
            var mark = document.createElement("span");
            mark.className = "v2-chain-mark";
            mark.textContent = String(idx + 1);
            var copy = document.createElement("span");
            copy.className = "v2-chain-copy";
            var name = document.createElement("b");
            name.textContent = p.name || p.id;
            var sub = document.createElement("small");
            sub.textContent = backendLabel(p.backend) + (idx === 0 ? " · 当前" : "");
            copy.appendChild(name);
            copy.appendChild(sub);
            node.appendChild(mark);
            node.appendChild(copy);
            node.addEventListener("click", function () {
                if (p.id !== manager.selectedId) cancelProfileTest();
                commitEditor();
                manager.selectedId = p.id;
                renderProfileList();
                renderEditor();
            });
            row.appendChild(node);
            if (idx < chain.length - 1) {
                var arrow = document.createElement("span");
                arrow.className = "v2-chain-arrow";
                arrow.setAttribute("aria-hidden", "true");
                arrow.textContent = "→";
                row.appendChild(arrow);
            }
        });
    }

    function renderProfileList() {
        var list = el("v2LlmList");
        if (!list) return;
        list.innerHTML = "";
        renderChain();
        if (!manager.profiles.length) {
            var empty = document.createElement("div");
            empty.className = "v2-profile-empty";
            empty.textContent = "还没有后端档案。点“添加后端”先建一套。";
            list.appendChild(empty);
            if (el("v2LlmCount")) el("v2LlmCount").textContent = "0 套";
            return;
        }
        manager.profiles.forEach(function (p) {
            var button = document.createElement("button");
            button.type = "button";
            button.className = "v2-profile" + (p.id === manager.selectedId ? " selected" : "");
            button.setAttribute("role", "option");
            button.setAttribute("aria-selected", p.id === manager.selectedId ? "true" : "false");
            button.setAttribute("data-v2-profile", p.id);

            var top = document.createElement("span");
            top.className = "v2-profile-top";
            var name = document.createElement("span");
            name.className = "v2-profile-name";
            name.textContent = p.name || p.id;
            var badge = document.createElement("span");
            var ci = chainIndexOf(p.id);
            if (ci === 0) {
                badge.className = "v2-pill ok";
                badge.textContent = "第一顺位";
            } else if (ci > 0) {
                badge.className = "v2-pill info";
                badge.textContent = "备用 " + (ci + 1);
            } else {
                badge.className = "v2-pill";
                badge.textContent = "未加入";
            }
            top.appendChild(name);
            top.appendChild(badge);

            var protocol = document.createElement("span");
            protocol.className = "v2-profile-protocol";
            protocol.textContent = backendLabel(p.backend) + (p.base_url ? " · " + p.base_url : "");
            var model = document.createElement("span");
            model.className = "v2-profile-model";
            model.textContent = p.model || "未填模型";
            button.appendChild(top);
            button.appendChild(protocol);
            button.appendChild(model);
            button.addEventListener("click", function () {
                if (p.id !== manager.selectedId) cancelProfileTest();
                commitEditor();
                manager.selectedId = p.id;
                renderProfileList();
                renderEditor();
            });
            list.appendChild(button);
        });
        if (el("v2LlmCount")) el("v2LlmCount").textContent = manager.profiles.length + " 套";
    }

    function renderEditor() {
        var p = selectedProfile();
        var fields = ["v2LlmNameInput", "v2LlmBackend", "v2LlmBase", "v2LlmModel", "v2LlmKey"];
        var actionIds = ["v2LlmSave", "v2LlmActivate", "v2LlmDelete", "v2LlmTest",
            "v2LlmChainToggle", "v2LlmMoveUp", "v2LlmMoveDown"];
        if (!p) {
            fields.forEach(function (id) { var f = el(id); if (f) { f.value = ""; f.disabled = true; } });
            actionIds.forEach(function (id) { var b = el(id); if (b) b.disabled = true; });
            if (el("v2LlmNameTitle")) el("v2LlmNameTitle").textContent = "还没有可编辑的档案";
            if (el("v2LlmSub")) el("v2LlmSub").textContent = "";
            if (el("v2LlmActiveBadge")) el("v2LlmActiveBadge").textContent = "";
            return;
        }
        var ci = chainIndexOf(p.id);
        var inChain = ci >= 0;
        var chain = chainIds();
        fields.forEach(function (id) { var f = el(id); if (f) f.disabled = manager.busy; });
        if (el("v2LlmNameTitle")) el("v2LlmNameTitle").textContent = p.name || "未命名后端";
        if (el("v2LlmSub")) {
            el("v2LlmSub").textContent = "档案 ID：" + p.id + " · " + backendLabel(p.backend)
                + (inChain ? " · 兜底顺位 " + (ci + 1) : " · 未加入兜底链");
        }
        if (el("v2LlmActiveBadge")) {
            if (ci === 0) {
                el("v2LlmActiveBadge").className = "v2-pill ok";
                el("v2LlmActiveBadge").textContent = "当前 · 第 1 顺位";
            } else if (ci > 0) {
                el("v2LlmActiveBadge").className = "v2-pill info";
                el("v2LlmActiveBadge").textContent = "备用 · 第 " + (ci + 1) + " 顺位";
            } else {
                el("v2LlmActiveBadge").className = "v2-pill";
                el("v2LlmActiveBadge").textContent = "未加入兜底链";
            }
        }
        if (el("v2LlmNameInput")) el("v2LlmNameInput").value = p.name || "";
        if (el("v2LlmBackend")) el("v2LlmBackend").value = p.backend || "openai_chat";
        if (el("v2LlmBase")) el("v2LlmBase").value = p.base_url || "";
        if (el("v2LlmModel")) el("v2LlmModel").value = p.model || "";
        if (el("v2LlmKey")) {
            el("v2LlmKey").value = "";
            el("v2LlmKey").placeholder = p.api_key
                ? "已保存，输入新值才覆盖"
                : (p.backend === "llama_cpp" || p.backend === "ollama" ? "本地后端通常留空" : "输入 API Key");
        }
        if (el("v2LlmActivate")) {
            el("v2LlmActivate").disabled = manager.busy || ci === 0;
            el("v2LlmActivate").textContent = ci === 0 ? "已是第一顺位"
                : (inChain ? "设为第一顺位" : "加入并设为第一顺位");
        }
        if (el("v2LlmChainToggle")) {
            el("v2LlmChainToggle").disabled = manager.busy || (inChain && chain.length <= 1);
            el("v2LlmChainToggle").textContent = inChain ? "移出兜底链" : "加入兜底链";
        }
        if (el("v2LlmMoveUp")) el("v2LlmMoveUp").disabled = manager.busy || !inChain || ci <= 0;
        if (el("v2LlmMoveDown")) el("v2LlmMoveDown").disabled = manager.busy || !inChain || ci >= chain.length - 1;
        if (el("v2LlmDelete")) el("v2LlmDelete").disabled = manager.busy || manager.profiles.length <= 1;
        if (el("v2LlmTestLine") && !el("v2LlmTestLine").classList.contains("ok") && !el("v2LlmTestLine").classList.contains("bad")) {
            el("v2LlmTestLine").textContent = "";
        }
        renderBackendOptions();
        if (el("v2LlmBackend")) el("v2LlmBackend").value = p.backend || "openai_chat";
        updateBackendHint();
    }

    function renderIclSummary() {
        var summary = el("v2IclSummary");
        if (!summary) return;
        summary.textContent = manager.builtins.length
            ? (manager.builtins.length + " 条内置示例 · 点击展开")
            : "高级设置 · 点击展开";
    }

    function renderIcl() {
        renderIclSummary();
        var enabled = el("v2IclEnabled");
        if (enabled) enabled.checked = manager.iclEnabled !== false;
        var text = el("v2IclText");
        if (text) text.value = manager.iclExamples || "";
        var list = el("v2IclList");
        if (!list) return;
        list.innerHTML = "";
        if (!manager.builtins.length) {
            var note = document.createElement("div");
            note.className = "v2-icl-item";
            note.textContent = "内置示例暂时读不到；保存后仍然会按服务端内置示例生效（若开关已开启）。";
            list.appendChild(note);
            return;
        }
        manager.builtins.forEach(function (item) {
            var box = document.createElement("div");
            box.className = "v2-icl-item";
            var label1 = document.createElement("span");
            label1.className = "v2-icl-label";
            label1.textContent = "用户说";
            var user = document.createElement("p");
            user.className = "v2-icl-user";
            user.textContent = item.user || "";
            var label2 = document.createElement("span");
            label2.className = "v2-icl-label";
            label2.textContent = "应当这样理解";
            var expected = document.createElement("p");
            expected.className = "v2-icl-expected";
            expected.textContent = item.expected || "";
            box.appendChild(label1);
            box.appendChild(user);
            box.appendChild(label2);
            box.appendChild(expected);
            list.appendChild(box);
        });
    }

    function applySettings(settings, options) {
        var opts = options || {};
        var llm = (settings && settings.llm) || {};
        // 局部保存后回填服务端快照时，保留另一区块尚未保存的本地编辑。
        var preserveProfiles = !!opts.preserveProfiles && manager.editorDirty;
        var preserveIcl = !!opts.preserveIcl && manager.iclDirty;
        if (!preserveProfiles) {
            manager.profiles = Array.isArray(llm.profiles) ? llm.profiles.map(clone) : [];
            var wanted = llm.active || (manager.profiles[0] && manager.profiles[0].id) || "";
            manager.chain = normalizeChain(llm.chain, wanted, manager.profiles);
            manager.active = manager.chain[0] || "";
            if (!byId(manager.profiles, manager.selectedId)) {
                manager.selectedId = manager.active || (manager.profiles[0] && manager.profiles[0].id) || "";
            }
            manager.editorDirty = false;   // 这份档案快照已与服务端对齐
            renderProfileList();
            renderEditor();
        }
        if (!preserveIcl) {
            manager.iclEnabled = llm.icl_enabled !== false;
            manager.iclExamples = llm.icl_examples || "";
            manager.iclDirty = false;
            renderIcl();
        }
        manager.loaded = true;
    }

    async function loadBackendOptions() {
        if (manager.optionsLoaded) return;
        if (manager.optionsLoading) return;   // 并发刷新共用一次在途请求
        manager.optionsLoading = true;
        try {
            var data = await fetchJson("/api/llm/options");
            if (Array.isArray(data.backends) && data.backends.length) manager.backends = data.backends;
            manager.builtins = Array.isArray(data.icl_builtin) ? data.icl_builtin : [];
            manager.optionsLoaded = true;
        } catch (e) {
            // 瞬时失败不得永久锁死：不置位，下次进入/刷新继续重试。
            manager.optionsLoaded = false;
        } finally {
            manager.optionsLoading = false;
        }
        renderBackendOptions();
        renderIcl();
    }

    async function refreshManager(settingsArg, options) {
        if (!managerEl()) return;
        var opts = options || {};
        if (manager.autosavePending > 0) {
            toast("大模型开关正在保存，请稍后再刷新");
            return;
        }
        if (opts.confirmDiscard && (manager.editorDirty || manager.iclDirty)) {
            if (!window.confirm("有未保存的档案或 ICL 修改，刷新会丢弃它们。确定继续？")) return;
        }
        var rev0 = manager.settingsRev;
        await loadBackendOptions();
        if (manager.autosavePending > 0 || manager.settingsRev !== rev0) return;
        var settings = settingsArg && typeof settingsArg === "object" ? settingsArg : null;
        if (settings) {
            applySettings(settings);
            return;
        }
        try {
            settings = await fetchJson("/api/settings");
            if (manager.autosavePending > 0 || manager.settingsRev !== rev0) return;
            applySettings(settings);
        } catch (e) {
            toast("读取后端档案失败：" + e.message);
        }
    }

    function setBusy(busy) {
        manager.busy = !!busy;
        [
            "v2LlmAdd", "v2LlmRefresh", "v2LlmRefresh2", "v2LlmSave",
            "v2LlmActivate", "v2LlmDelete", "v2LlmTest", "v2IclSave",
            "v2LlmChainToggle", "v2LlmMoveUp", "v2LlmMoveDown"
        ].forEach(function (id) { var b = el(id); if (b) b.disabled = !!busy; });
        renderEditor();
    }

    function commitEditor() {
        var p = selectedProfile();
        if (!p) return;
        if (el("v2LlmNameInput")) p.name = el("v2LlmNameInput").value.trim();
        if (el("v2LlmBackend")) p.backend = el("v2LlmBackend").value;
        if (el("v2LlmBase")) p.base_url = el("v2LlmBase").value.trim();
        if (el("v2LlmModel")) p.model = el("v2LlmModel").value.trim();
        var key = el("v2LlmKey") && el("v2LlmKey").value;
        if (key) p.api_key = key;
        if (p.name === "" || p.name === undefined) p.name = p.id || "未命名后端";
    }

    function syncLegacyFields(p) {
        if (!p) return;
        var base = document.getElementById("llm_base");
        var model = document.getElementById("llm_model");
        var key = document.getElementById("llm_key");
        var stream = document.getElementById("llm_stream");
        if (base) base.value = p.base_url || "";
        if (model) model.value = p.model || "";
        if (stream) stream.checked = p.stream !== false;
        if (key) {
            key.value = "";
            key.placeholder = p.api_key || "";
        }
    }

    async function saveProfiles(message) {
        commitEditor();
        if (!manager.profiles.length) {
            toast("至少保留一套后端档案");
            return false;
        }
        manager.editorDirty = true;
        bumpSettingsRev();
        setBusy(true);
        try {
            var data = await postJson("/api/settings", {
                llm: { profiles: manager.profiles, active: manager.active, chain: manager.chain }
            });
            // 保存档案不回填 ICL 区块：用户可能正有未保存的 ICL 编辑。
            applySettings(data.settings || {}, { preserveIcl: true });
            var p = byId(manager.profiles, manager.active);
            syncLegacyFields(p);
            toast(message || "后端档案已保存");
            return true;
        } catch (e) {
            toast("保存后端档案失败：" + e.message);
            return false;
        } finally {
            setBusy(false);
        }
    }

    function newProfile(presetId) {
        var preset = presetDefaults[presetId] || presetDefaults.openai_chat;
        var id = "p" + Date.now().toString(36) + Math.random().toString(36).slice(2, 6);
        return {
            id: id,
            name: preset.name,
            backend: preset.backend,
            base_url: preset.base_url,
            api_key: "",
            model: preset.model || "",
            temperature: 0.3,
            stream: true,
            timeout_s: 0,
            max_tokens: 0
        };
    }

    function clearTestLine() {
        var line = el("v2LlmTestLine");
        if (!line) return;
        line.className = "v2-test-line";
        line.textContent = "";
    }

    // 切档时取消在途测试并清空共享结果行，避免 A 档案的结果显示在 B 档案下。
    function cancelProfileTest() {
        var hadTest = manager.testActive;
        manager.testTicket = (manager.testTicket || 0) + 1;
        manager.testActive = false;
        if (manager.testController) {
            var controller = manager.testController;
            manager.testController = null;
            try { controller.abort(); } catch (e) { /* 忽略 */ }
        }
        clearTestLine();
        if (hadTest) setBusy(false);
    }

    async function testConnection() {
        commitEditor();
        var p = selectedProfile();
        if (!p) return;
        var line = el("v2LlmTestLine");
        if (line) {
            line.className = "v2-test-line";
            line.textContent = "正在测试 " + backendLabel(p.backend) + "…";
        }
        manager.testTicket = (manager.testTicket || 0) + 1;
        var ticket = manager.testTicket;
        manager.testActive = true;
        setBusy(true);
        var controller = new AbortController();
        manager.testController = controller;
        // 后端连接探测自身超时 65s：前端定时器必须更长，避免慢本地模型被误报超时。
        var timer = setTimeout(function () { controller.abort(); }, 75000);
        try {
            var data = await fetchJson("/api/llm/probe", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ profile: p }),
                signal: controller.signal
            });
            if (manager.testTicket !== ticket || manager.selectedId !== p.id) return;
            if (line) {
                line.className = "v2-test-line ok";
                line.textContent = "连接成功 · " + backendLabel(data.backend) + (data.latency_ms != null ? " · " + data.latency_ms + " ms" : "");
            }
        } catch (e) {
            if (manager.testTicket !== ticket || manager.selectedId !== p.id) return;
            if (line) {
                line.className = "v2-test-line bad";
                line.textContent = "连接失败：" + (e.name === "AbortError" ? "请求超时" : e.message);
            }
        } finally {
            clearTimeout(timer);
            if (manager.testTicket === ticket) {
                manager.testActive = false;
                manager.testController = null;
                setBusy(false);
            }
        }
    }

    async function moveSelectedChain(delta) {
        commitEditor();
        var p = selectedProfile();
        if (!p) return;
        var oldChain = chainIds().slice();
        var oldActive = manager.active;
        var idx = oldChain.indexOf(p.id);
        var to = idx + delta;
        if (idx < 0 || to < 0 || to >= oldChain.length) return;
        var next = oldChain.slice();
        var tmp = next[idx];
        next[idx] = next[to];
        next[to] = tmp;
        manager.chain = next;
        syncActiveFromChain();
        var ok = await saveProfiles("已更新兜底调用顺序");
        if (!ok) {
            manager.chain = oldChain;
            manager.active = oldActive;
        }
        renderProfileList();
        renderEditor();
    }

    function bindManager() {
        [
            ["v2LlmRefresh", function () { refreshManager(null, { confirmDiscard: true }); }],
            ["v2LlmRefresh2", function () { refreshManager(null, { confirmDiscard: true }); }],
            ["v2LlmAdd", openAddModal],
            ["v2LlmSave", function () { saveProfiles(); }],
            ["v2LlmTest", testConnection],
            ["v2LlmChainToggle", async function () {
                commitEditor();
                var p = selectedProfile();
                if (!p) return;
                var oldChain = chainIds().slice();
                var oldActive = manager.active;
                var idx = oldChain.indexOf(p.id);
                if (idx >= 0) {
                    if (oldChain.length <= 1) return;
                    manager.chain = oldChain.filter(function (id) { return id !== p.id; });
                } else {
                    manager.chain = oldChain.concat([p.id]);
                }
                syncActiveFromChain();
                var ok = await saveProfiles(idx >= 0 ? "已从兜底链移除" : "已加入兜底链");
                if (!ok) {
                    manager.chain = oldChain;
                    manager.active = oldActive;
                }
                renderProfileList();
                renderEditor();
            }],
            ["v2LlmMoveUp", function () { moveSelectedChain(-1); }],
            ["v2LlmMoveDown", function () { moveSelectedChain(1); }],
            ["v2LlmActivate", async function () {
                commitEditor();
                var p = selectedProfile();
                if (!p) return;
                var oldChain = chainIds().slice();
                var oldActive = manager.active;
                var wasIn = chainIndexOf(p.id) >= 0;
                manager.chain = [p.id].concat(oldChain.filter(function (id) { return id !== p.id; }));
                syncActiveFromChain();
                var ok = await saveProfiles(wasIn ? "已设为第一顺位" : "已加入并设为第一顺位");
                if (!ok) {
                    manager.chain = oldChain;
                    manager.active = oldActive;
                }
                renderProfileList();
                renderEditor();
            }],
            ["v2LlmDelete", async function () {
                commitEditor();
                var p = selectedProfile();
                if (!p || manager.profiles.length <= 1) return;
                if (!confirm("删除后端档案「" + (p.name || p.id) + "」？")) return;
                var oldChain = chainIds().slice();
                manager.profiles = manager.profiles.filter(function (x) { return x.id !== p.id; });
                manager.chain = oldChain.filter(function (id) { return id !== p.id; });
                if (!manager.chain.length && manager.profiles.length) {
                    manager.chain = [manager.profiles[0].id];
                }
                syncActiveFromChain();
                manager.selectedId = manager.active
                    || (manager.profiles[0] && manager.profiles[0].id) || "";
                var ok = await saveProfiles("后端档案已删除");
                if (!ok) { refreshManager(); return; }
                renderProfileList();
                renderEditor();
            }],
            ["v2IclSave", async function () {
                commitEditor();   // 档案编辑先落到内存，避免保存 ICL 时被 renderEditor 清掉
                setBusy(true);
                try {
                    var data = await postJson("/api/settings", {
                        llm: {
                            icl_enabled: !!(el("v2IclEnabled") && el("v2IclEnabled").checked),
                            icl_examples: (el("v2IclText") && el("v2IclText").value) || ""
                        }
                    });
                    // 保存 ICL 不回填档案区块：用户可能正有未保存的档案编辑。
                    applySettings(data.settings || {}, { preserveProfiles: true });
                    toast("ICL 设置已保存");
                } catch (e) {
                    toast("保存 ICL 设置失败：" + e.message);
                } finally {
                    setBusy(false);
                }
            }]
        ].forEach(function (pair) {
            var b = el(pair[0]);
            if (b) b.addEventListener("click", pair[1]);
        });

        var backendSelect = el("v2LlmBackend");
        if (backendSelect) {
            backendSelect.addEventListener("change", function () {
                var info = backendInfo(backendSelect.value);
                var base = el("v2LlmBase");
                if (base && !base.value.trim() && info) base.value = info.default_base_url || "";
                manager.editorDirty = true;
                bumpSettingsRev();
                updateBackendHint();
            });
        }
        ["v2LlmNameInput", "v2LlmBase", "v2LlmModel", "v2LlmKey"].forEach(function (id) {
            var input = el(id);
            if (input) input.addEventListener("input", function () {
                manager.editorDirty = true;
                bumpSettingsRev();
                if (id === "v2LlmNameInput") {
                    var p = selectedProfile();
                    if (p) p.name = input.value.trim();
                }
            });
        });
        var iclToggle = el("v2IclEnabled");
        if (iclToggle) {
            iclToggle.addEventListener("change", function () {
                var p = manager.iclEnabled;
                manager.iclEnabled = iclToggle.checked;
                if (p !== manager.iclEnabled) {
                    manager.iclDirty = true;
                    bumpSettingsRev();
                }
            });
        }
        var iclText = el("v2IclText");
        if (iclText) {
            iclText.addEventListener("input", function () {
                manager.iclDirty = true;
                bumpSettingsRev();
            });
        }
        var modal = el("v2LlmAddModal");
        if (modal) {
            modal.addEventListener("click", function (ev) {
                if (ev.target === modal) closeAddModal();
            });
            var close = el("v2LlmAddClose");
            if (close) close.addEventListener("click", closeAddModal);
            Array.prototype.forEach.call(modal.querySelectorAll("[data-v2-preset]"), function (btn) {
                btn.addEventListener("click", function () {
                    var p = newProfile(btn.getAttribute("data-v2-preset"));
                    manager.profiles.push(p);
                    manager.selectedId = p.id;
                    manager.editorDirty = true;
                    bumpSettingsRev();
                    closeAddModal();
                    renderProfileList();
                    renderEditor();
                    if (el("v2LlmNameInput")) el("v2LlmNameInput").focus();
                    toast("已添加草稿，填好后点“保存档案”，再加入兜底链");
                });
            });
            document.addEventListener("keydown", function (ev) {
                if (ev.key === "Escape" && modal && !modal.hidden) closeAddModal();
            });
        }
        var engineSave = el("v2EngineSave");
        if (engineSave) {
            engineSave.addEventListener("click", function () {
                var old = el("saveBtn");
                if (old && !old.disabled) {
                    old.click();
                    return;
                }
                // 设置尚未加载完成（或保存按钮在途禁用）时不能静默无反应：
                // disabled 的 saveBtn.click() 不派发 click，用户会误以为已保存。
                toast("设置尚未加载完成，请稍后再试");
            });
        }
    }

    function openAddModal() {
        var modal = el("v2LlmAddModal");
        if (!modal) return;
        modal.hidden = false;
        var first = modal.querySelector("[data-v2-preset]");
        if (first) first.focus();
    }
    function closeAddModal() {
        var modal = el("v2LlmAddModal");
        if (modal) modal.hidden = true;
    }

    function wrapLegacySave() {
        var btn = el("saveBtn");
        if (!btn || btn.dataset.v2SaveWrapped === "1" || typeof btn.onclick !== "function") return;
        var original = btn.onclick;
        btn.onclick = async function (ev) {
            var result = await original.call(this, ev);
            // 旧“保存设置”仍可改全局开关与方案级 stream。保存完成后重读一次
            // /api/settings，避免多后端面板里的旧快照把刚保存的字段覆盖回去。
            // 但管理页还有未保存的档案/ICL 编辑时不得用服务端快照把它们清掉。
            if (managerEl() && manager.loaded && !manager.editorDirty && !manager.iclDirty) {
                try { await refreshManager(); } catch (e) { /* 旧保存已自行提示 */ }
            }
            return result;
        };
        btn.dataset.v2SaveWrapped = "1";
    }

    // 大模型四个全局开关改动即保存。它们的旧保存按钮被移到“设备与设置”里，
    // 若必须找那个按钮，用户勾选“启用”后会误以为已经保存（线上曾因此长期
    // llm.enabled=false）。POST 只带本字段，settings.update 深合并，不会碰
    // 同一页其它尚未保存的编辑；失败时回滚勾选并明确提示。
    var llmAutosaveQueue = Promise.resolve();
    var LLM_AUTOSAVE_FIELDS = [
        ["llm_enabled", "enabled", "大模型兜底"],
        ["llm_stream", "stream", "流式回答"],
        ["llm_scene_write", "allow_scene_write", "大模型写语音场景权限"],
        ["llm_auto_write", "allow_automation_write", "大模型写自动化权限"]
    ];

    function initLlmAutoSave() {
        LLM_AUTOSAVE_FIELDS.forEach(function (spec) {
            var input = el(spec[0]);
            if (!input || input.dataset.v2AutosaveBound === "1") return;
            input.dataset.v2AutosaveBound = "1";
            input.addEventListener("change", function () {
                var desired = !!input.checked;
                var key = spec[1];
                var label = spec[2];
                // 初始设置尚未加载完成时，DOM 里是空默认值：不能把这次勾选当用户修改写回。
                if (typeof window !== "undefined" && typeof window.v2SettingsReady === "function"
                        && !window.v2SettingsReady()) {
                    input.checked = !desired;
                    toast("设置尚未加载完成，暂不能自动保存：" + label);
                    return;
                }
                input.disabled = true;
                manager.autosavePending += 1;   // 在途期间禁止设置重载覆盖这个复选框
                bumpSettingsRev();
                llmAutosaveQueue = llmAutosaveQueue.then(function () {
                    var patch = { llm: {} };
                    patch.llm[key] = desired;
                    return postJson("/api/settings", patch).then(function (data) {
                        // 以服务端返回值为准回写：慢网下旧 GET 快照不能把已保存的开关翻回去。
                        var saved = data && data.settings && data.settings.llm;
                        if (saved && Object.prototype.hasOwnProperty.call(saved, key)) {
                            input.checked = !!saved[key];
                        }
                        toast("已自动保存：" + label + (desired ? "已开启" : "已关闭"));
                        if (typeof window.refreshStatus === "function") {
                            try { window.refreshStatus(); } catch (error) { /* 概览刷新失败不影响已保存事实 */ }
                        }
                    }).catch(function (error) {
                        input.checked = !desired;
                        toast("自动保存失败，已恢复原状态：" + (error && error.message ? error.message : "请重试"));
                    }).then(function () {
                        input.disabled = false;
                        manager.autosavePending = Math.max(0, manager.autosavePending - 1);
                    });
                });
            });
        });
    }

    // W-2 同源加固：legacy STT/TTS/NLU 字段在首次 GET 返回前被用户编辑时递增设置版本，
    // 让 loadSettings 的同一版本守卫整份丢弃旧快照，不覆盖用户已编辑的字段。
    // 程序化写值（loadSettings/syncBoxes）不触发 input/change，故不会误增版本。
    function bindLegacySettingsGuard() {
        var settings = document.getElementById("tab-settings");
        if (!settings || settings.dataset.v2LegacyGuard === "1") return;
        settings.dataset.v2LegacyGuard = "1";
        var bump = function () { bumpSettingsRev("legacy"); };
        settings.addEventListener("input", bump);
        settings.addEventListener("change", bump);
        // D-2（v1.7.20）：prepareLegacyDom 把「音乐」「安全与省电」两卡搬进了 #tab-system
        // （devices 页）。守卫必须跟着 DOM 归属走：否则首开 devices 慢 GET 期间编辑
        // req_token/fallback/音乐映射不 bump 版本，W-2 守卫不丢旧快照，未保存编辑被旧值
        // 静默覆盖（与 models 页保护对齐）。程序化写值不触发 input/change，不会误增版本。
        var system = document.getElementById("tab-system");
        if (system && system.dataset.v2LegacyGuard !== "1") {
            system.dataset.v2LegacyGuard = "1";
            system.addEventListener("input", bump);
            system.addEventListener("change", bump);
        }
        // 2026-12-31：音乐设置卡搬到独立「音乐」页，#tab-music 内的编辑同样要
        // 递增版本（未保存的音乐映射/端点不能被慢 GET 的旧设置快照覆盖）。
        var music = document.getElementById("tab-music");
        if (music && music.dataset.v2LegacyGuard !== "1") {
            music.dataset.v2LegacyGuard = "1";
            music.addEventListener("input", bump);
            music.addEventListener("change", bump);
        }
    }

    function init() {
        prepareLegacyDom();
        buildManager();
        wrapLegacySave();
        initLlmAutoSave();
        bindLegacySettingsGuard();
        initTopTabs();
        initGoto();
        if (managerEl()) {
            renderBackendOptions();
        }
        // 管理页支持 ?tab= 与 #hash 直达（例如 ?tab=engine、?tab=voice）。
        setTopTab(resolveInitialTab());
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", init);
    } else {
        init();
    }
})();
