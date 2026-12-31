/*
 * 慧尖语音 · 晨光 / 星光交互（v1.7.23）
 *
 * 只增强视图层：
 * - 主题切换（与网关加载项共用 localStorage key：huijian-theme）
 * - 顶栏「语音概览」胶囊展开/收起；版本不一致或核心未就绪时自动展开告警
 * - 概览「运行信息」默认折叠，按 status.json 回填版本/运行时长/会话数
 * - 概览 Music Assistant 摘要（状态读取失败只降级显示，不影响管理功能）
 */
(function () {
    "use strict";

    var THEME_KEY = "huijian-theme";
    var root = document.documentElement;

    function ingressBase() {
        return window.location.pathname.replace(/\/[^/]*$/, "/");
    }

    function fetchJson(path) {
        var url = ingressBase() + String(path || "").replace(/^\//, "");
        return fetch(url, { credentials: "same-origin", cache: "no-store" }).then(function (r) {
            if (!r.ok) throw new Error("HTTP " + r.status);
            return r.json();
        });
    }

    /* ── 主题：暗 = 星光，亮 = 晨光 ─────────────────────────────── */
    function currentTheme() {
        return root.getAttribute("data-theme") === "light" ? "light" : "dark";
    }

    function syncThemeUi() {
        var theme = currentTheme();
        var btn = document.getElementById("themeToggle");
        if (btn) {
            btn.setAttribute("aria-checked", theme === "dark" ? "true" : "false");
            btn.title = theme === "dark" ? "当前：星光 · 点击切换到晨光" : "当前：晨光 · 点击切换到星光";
            btn.setAttribute("aria-label", theme === "dark" ? "当前星光，切换到晨光" : "当前晨光，切换到星光");
        }
        var meta = document.querySelector('meta[name="theme-color"]');
        if (meta) meta.setAttribute("content", theme === "light" ? "#eef6fc" : "#040916");
    }

    function applyTheme(theme) {
        root.setAttribute("data-theme", theme === "light" ? "light" : "dark");
        syncThemeUi();
    }

    function toggleTheme() {
        var next = currentTheme() === "light" ? "dark" : "light";
        applyTheme(next);
        try { window.localStorage.setItem(THEME_KEY, next); } catch (e) { /* 隐私模式：仅本次生效 */ }
    }

    function initTheme() {
        var btn = document.getElementById("themeToggle");
        if (btn) btn.addEventListener("click", toggleTheme);
        window.addEventListener("storage", function (ev) {
            if (ev && ev.key === THEME_KEY) applyTheme(ev.newValue);
        });
        syncThemeUi();
    }

    /* ── 语音概览：默认收起，点顶栏「语音概览」展开 ─────────────── */
    function initOverview() {
        var btn = document.getElementById("voiceOverviewBtn");
        var panel = document.getElementById("voiceOverview");
        if (!btn || !panel) return;

        function setOpen(open) {
            panel.hidden = !open;
            btn.setAttribute("aria-expanded", open ? "true" : "false");
            btn.title = open ? "收起语音服务概览" : "展开语音服务概览";
            document.body.classList.toggle("voice-overview-open", !!open);
        }

        btn.addEventListener("click", function () {
            setOpen(panel.hidden);
        });

        // 离开概览时收起浮层，避免它盖在新页签的首屏上；点击面板内部不关闭。
        document.addEventListener("click", function (ev) {
            if (panel.hidden || !ev.target || !ev.target.closest) return;
            if (ev.target.closest("#voiceOverviewBtn") || ev.target.closest("#voiceOverview")) return;
            if (ev.target.closest(".top-tab") || ev.target.closest("[data-v2-goto]")) setOpen(false);
        });

        document.addEventListener("keydown", function (ev) {
            if (ev.key === "Escape" && !panel.hidden) {
                setOpen(false);
                btn.focus();
            }
        });

        // 版本不一致 / 核心未就绪属于必须被看见的异常：状态刷新后自动展开概览。
        var alertEl = document.getElementById("versionAlert");
        if (alertEl) {
            try {
                new MutationObserver(function () {
                    if (!alertEl.hidden) setOpen(true);
                }).observe(alertEl, { attributes: true, attributeFilter: ["hidden"] });
            } catch (e) { /* 老 WebView 无 MutationObserver：仍可在概览里看到告警 */ }
            window.setTimeout(function () { if (!alertEl.hidden) setOpen(true); }, 600);
        }

        window.HuijianVoiceOverview = {
            open: function () { setOpen(true); },
            close: function () { setOpen(false); }
        };
    }

    /* ── 运行信息：折叠卡里的实时读数 ───────────────────────────── */
    function fmtUptime(seconds) {
        var sec = Number(seconds);
        if (!isFinite(sec) || sec < 0) return "–";
        if (sec > 86400) return (sec / 86400).toFixed(1) + " 天";
        var hours = Math.floor(sec / 3600);
        var minutes = Math.floor((sec % 3600) / 60);
        return hours + " 时 " + minutes + " 分";
    }

    function setBadge(id, text, cls) {
        var el = document.getElementById(id);
        if (!el) return;
        el.className = "badge " + (cls || "badge-gray");
        el.textContent = text;
    }

    function setText(id, text) {
        var el = document.getElementById(id);
        if (el) el.textContent = text;
    }

    function updateRuntime(st) {
        if (!st || typeof st !== "object") return;
        var front = (typeof CURRENT_VERSION !== "undefined" && CURRENT_VERSION) || "";
        var core = st.version || "";
        if (core) {
            setText("runtimeCoreVersion", "v" + core);
            setText("runtimePeek", "核心 v" + core);
            setText("runtimeVersion", front ? "v" + front : "v" + core);
        }
        setText("runtimeUptime", fmtUptime(st.uptime_s));
        setText("runtimeSessions", st.sessions == null ? "–" : String(st.sessions));
        var sttName = st.stt_kind === "sensevoice" ? "SenseVoice"
            : st.stt_kind === "firered_ctc" ? "FireRedASR2-CTC"
            : st.stt_kind === "firered_aed" ? "FireRedASR2-AED" : "";
        if (st.stt_loaded) setBadge("sttStateBadge", "已加载" + (sttName ? " · " + sttName : ""), "badge-ok");
        else setBadge("sttStateBadge", "未就绪", "badge-warn");
        if (st.tts_loaded) setBadge("ttsStateBadge", "已加载", "badge-ok");
        else setBadge("ttsStateBadge", "未就绪", "badge-warn");
    }

    function refreshRuntime() {
        if (document.visibilityState === "hidden") return;
        fetchJson("status.json").then(updateRuntime).catch(function () {
            setText("runtimeCoreVersion", "–");
            setText("runtimeUptime", "–");
            setText("runtimeSessions", "–");
            setBadge("sttStateBadge", "状态未知", "badge-warn");
            setBadge("ttsStateBadge", "状态未知", "badge-warn");
        });
    }

    /* ── 概览 Music Assistant 摘要 ──────────────────────────────── */
    function updateMusicSummary(j) {
        var badge = document.getElementById("overviewMaBadge");
        var title = document.getElementById("overviewMaTitle");
        var desc = document.getElementById("overviewMaDesc");
        var box = document.getElementById("overviewMaPlayers");
        if (!badge || !title || !desc) return;
        if (box) { box.textContent = ""; box.hidden = true; }
        if (!j || j.ok === false) {
            setBadge("overviewMaBadge", "状态不可读", "badge-warn");
            title.textContent = "Music Assistant 状态读取失败";
            desc.textContent = "不影响语音引擎；可进入「音乐」页重新检查或安装。";
            return;
        }
        var integ = j.integration || {};
        var srv = j.server || {};
        var players = Array.isArray(j.players) ? j.players : [];
        var current = "";
        var want = (j.music && j.music.player_entity) || "";
        for (var i = 0; i < players.length; i += 1) {
            if (players[i] && players[i].entity_id === want) {
                current = players[i].name || players[i].entity_id || "";
                break;
            }
        }
        if (srv.reachable) {
            setBadge("overviewMaBadge", "运行中", "badge-ok");
            title.textContent = "Music Assistant" + (srv.version ? " v" + srv.version : "");
            var bits = [];
            bits.push(integ.loaded ? "集成已加载" : "集成状态待确认");
            bits.push(players.length ? players.length + " 个在线播放器" : "暂无在线播放器");
            if (current) bits.push("当前端点：" + current);
            desc.textContent = bits.join(" · ");
            if (box && players.length) {
                box.hidden = false;
                players.slice(0, 3).forEach(function (p) {
                    if (!p) return;
                    var row = document.createElement("div");
                    row.className = "om-player";
                    var name = document.createElement("span");
                    name.className = "om-player-name";
                    name.textContent = p.name || p.entity_id || "播放器";
                    var state = p.state === "playing" ? "播放中"
                        : p.state === "paused" ? "已暂停"
                        : p.state === "idle" ? "待机" : String(p.state || "未知");
                    var meta = document.createElement("span");
                    meta.className = "om-player-meta";
                    meta.textContent = (p.title ? p.title + (p.artist ? " - " + p.artist : "") + " · " : "")
                        + state + (p.muted ? " · 已静音" : "");
                    row.appendChild(name);
                    row.appendChild(meta);
                    box.appendChild(row);
                });
            }
        } else if (integ.installed) {
            setBadge("overviewMaBadge", "未响应", "badge-warn");
            title.textContent = "Music Assistant 已添加，但服务未响应";
            desc.textContent = "到「音乐」页查看安装/启动指引；音箱不出声时先确认 MA 的输出设置。";
        } else {
            setBadge("overviewMaBadge", "未添加", "badge-warn");
            title.textContent = "还没有添加 Music Assistant";
            desc.textContent = "到「音乐」页一步安装并添加；语音点歌由 MA 托管到实际音箱。";
        }
    }

    function refreshMusicSummary() {
        if (document.visibilityState === "hidden") return;
        fetchJson("api/music/status").then(updateMusicSummary).catch(function () {
            updateMusicSummary({ ok: false });
        });
    }

    function init() {
        initTheme();
        initOverview();
        refreshRuntime();
        refreshMusicSummary();
        window.setInterval(refreshRuntime, 15000);
        window.setInterval(refreshMusicSummary, 20000);
        document.addEventListener("visibilitychange", function () {
            if (document.visibilityState === "visible") {
                refreshRuntime();
                refreshMusicSummary();
            }
        });
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", init, { once: true });
    } else {
        init();
    }
})();
