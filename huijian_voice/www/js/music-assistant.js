/*
 * 音乐 · Music Assistant 页（语音加载项 Web，2026-12-31）
 *
 * 只调用加载项自己的 /api/music/*（admin API → HA REST 配置流程）。
 * 添加/安装 Music Assistant 加载项与集成由 Home Assistant 的
 * music_assistant 配置流程完成，本页只驱动并展示流程状态。
 * 依赖 index.html 提供的全局 api / post / toast / esc0 与
 * seedMusicPanel / refreshMusicPanel / _maCollect（音乐设置卡）。
 */
(function () {
    "use strict";

    var MA = {
        status: null,
        loading: false,
        flowId: "",
        flow: null,
        flowBusy: false,
        flowStartedAt: 0,
        pollTimer: null,
        pollBusy: false,
        flowEpoch: 0,
        musicSeeded: false,
        autoAdvanced: "",
        cancelBusy: false,
        formDraft: null,
        pollNote: ""
    };
    var FLOW_KEY = "huijian.ma.flow";
    var POLL_MS = 2000;
    var MAX_POLL_MS = 15 * 60 * 1000;

    function $(id) { return document.getElementById(id); }

    function esc(v) {
        if (typeof esc0 === "function") return esc0(v);
        return String(v == null ? "" : v).replace(/[&<>"]/g, function (c) {
            return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c];
        });
    }

    function haUrl(path) { return window.location.origin + String(path || ""); }

    function frontendBase() {
        try {
            if (String(window.location.pathname || "").indexOf("/api/hassio_ingress/") === 0)
                return window.location.origin;
        } catch (e) { /* 非 HA Ingress 访问时不发送 origin */ }
        return "";
    }

    function setupUrl(path) {
        var base = frontendBase();
        if (!base) return path;
        return path + (path.indexOf("?") >= 0 ? "&" : "?")
            + "frontend_base=" + encodeURIComponent(base);
    }

    function badge(text, cls) {
        return '<span class="badge ' + esc(cls) + '">' + esc(text) + "</span>";
    }

    function link(url, text) {
        return '<a class="ma-link" href="' + esc(url) + '" target="_blank" rel="noopener noreferrer">'
            + esc(text) + "</a>";
    }

    function statusRow(label, badgeHtml, textHtml) {
        return '<div class="ma-status-row"><span class="ma-status-label">' + esc(label)
            + '</span>' + badgeHtml + '<span class="ma-status-val">' + textHtml + "</span></div>";
    }

    /* ── 状态渲染 ─────────────────────────────────────────────── */
    function renderStatus(j) {
        var body = $("maStatusBody");
        if (!body) return;
        if (!j || j.ok === false) {
            body.innerHTML = '<div class="hint ma-error">'
                + esc((j && j.error) || "状态读取失败") + "</div>";
            return;
        }
        var integ = j.integration || {};
        var srv = j.server || {};
        var rows = [];

        var ib, it;
        if (!integ.checked) {
            ib = badge("读取失败", "badge-warn");
            it = esc(integ.error || "HA 通道未就绪，无法读取 Music Assistant 集成状态");
        } else if (integ.loaded) {
            ib = badge("已加载", "badge-ok");
            it = esc(integ.title || "Music Assistant") + " · 集成已添加到 HA";
        } else if (integ.installed) {
            ib = badge("已添加 · " + (integ.state || "未加载"), "badge-warn");
            it = "集成已在 HA 里，但当前没有加载成功"
                + (integ.error ? "：" + esc(integ.error) : "。请到 HA 集成页查看错误，或重启 HA 后再试。");
        } else {
            ib = badge("未添加", "badge-warn");
            it = "HA 里还没有 Music Assistant 集成";
        }
        rows.push(statusRow("集成", ib, it));

        var sb, st;
        if (srv.reachable) {
            sb = badge("运行中", "badge-ok");
            st = "Music Assistant" + (srv.version ? " v" + esc(srv.version) : "")
                + (srv.onboard_done === false ? " · 还需要完成初始设置" : " · 已完成初始设置");
        } else {
            sb = badge("未响应", "badge-err");
            st = "连不上 Music Assistant 服务"
                + (srv.error ? "（" + esc(srv.error) + "）" : "")
                + "：加载项可能未安装、未启动，或还没完成初始设置。";
        }
        rows.push(statusRow("MA 服务", sb, st));

        var ps = Array.isArray(j.players) ? j.players : [];
        rows.push(statusRow("播放器",
            ps.length ? badge(ps.length + " 个在线", "badge-ok") : badge("暂无在线", "badge-warn"),
            "Music Assistant 平台的播放器"
                + (j.players_unavailable ? "，另有 " + esc(j.players_unavailable) + " 个离线" : "")));

        var actions = [];
        if (srv.reachable) {
            actions.push(link(haUrl(j.app_path || "/app/d5369777_music_assistant"),
                "打开 Music Assistant"));
        }
        actions.push(link(haUrl(j.addon_path || "/hassio/addon/d5369777_music_assistant/info"),
            "打开加载项页面"));
        actions.push(link(haUrl("/config/integrations/integration/music_assistant"),
            "HA 集成页"));
        body.innerHTML = '<div class="ma-status-grid">' + rows.join("") + "</div>"
            + '<div class="ma-actions">' + actions.join("") + "</div>";
    }

    function renderPlayers(j) {
        var box = $("maPlayersBody");
        if (!box) return;
        if (!j || j.ok === false) {
            box.className = "hint";
            box.textContent = (j && j.error) || "播放器列表读取失败";
            return;
        }
        var ps = Array.isArray(j.players) ? j.players : [];
        var cur = (j.music && j.music.player_entity) || "";
        box.className = "";
        if (!ps.length) {
            box.innerHTML = '<div class="hint">HA 里没有发现在线的 Music Assistant 播放器。'
                + "先点「打开 Music Assistant」添加音箱/播放器提供方，并把播放输出设为实际音箱。</div>";
            return;
        }
        box.innerHTML = ps.map(function (p) {
            var stateText = p.state === "playing" ? "播放中"
                : p.state === "paused" ? "已暂停"
                : p.state === "idle" ? "待机" : String(p.state || "未知");
            var stateCls = p.state === "playing" ? "badge-ok"
                : p.state === "paused" ? "badge-info" : "badge-gray";
            var meta = "实体 " + p.entity_id
                + (p.title ? " · " + p.title + (p.artist ? " - " + p.artist : "") : "")
                + (p.muted ? " · 已静音" : "");
            var isCur = p.entity_id === cur;
            return '<div class="ma-player"><div class="ma-player-main">'
                + '<div class="ma-player-name">' + esc(p.name) + " " + badge(stateText, stateCls)
                + (isCur ? " " + badge("当前端点", "badge-info") : "")
                + '</div><div class="ma-player-meta">' + esc(meta) + "</div></div>"
                + '<div><button type="button" class="v2-btn" data-ma-set-default="' + esc(p.entity_id)
                + '"' + (isCur || MA.loading ? " disabled" : "") + ">"
                + (isCur ? "当前默认端点" : "设为默认端点") + "</button></div></div>";
        }).join("") + (j.players_unavailable
            ? '<div class="hint">另有 ' + esc(j.players_unavailable)
                + " 个 Music Assistant 播放器离线，未列出。</div>" : "");
        Array.prototype.forEach.call(box.querySelectorAll("[data-ma-set-default]"), function (btn) {
            btn.onclick = function () {
                setDefaultEndpoint(btn.getAttribute("data-ma-set-default"));
            };
        });
    }

    /* ── Music Assistant 添加流程 ─────────────────────────────── */
    function saveFlow() {
        try {
            if (MA.flowId) sessionStorage.setItem(FLOW_KEY, JSON.stringify({
                id: MA.flowId, at: MA.flowStartedAt || Date.now()
            }));
            else sessionStorage.removeItem(FLOW_KEY);
        } catch (e) { /* 隐私模式禁用存储：仅影响刷新后续跑 */ }
    }

    function loadFlow() {
        try {
            var raw = JSON.parse(sessionStorage.getItem(FLOW_KEY) || "null");
            if (raw && raw.id && Date.now() - Number(raw.at || 0) < MAX_POLL_MS) {
                MA.flowId = String(raw.id);
                MA.flowStartedAt = Number(raw.at) || Date.now();
            } else {
                sessionStorage.removeItem(FLOW_KEY);
            }
        } catch (e) { /* 坏存储值忽略 */ }
    }

    function clearFlow() {
        stopPolling();
        MA.flowId = "";
        MA.flow = null;
        MA.flowStartedAt = 0;
        MA.autoAdvanced = "";
        MA.formDraft = null;
        MA.pollNote = "";
        saveFlow();
    }

    function _draftKey(flow) {
        var id = (flow && flow.flow_id) || MA.flowId || "";
        return String(id) + "|" + String((flow && flow.type) || "")
            + "|" + String((flow && flow.step_id) || "");
    }

    function _draftFor(flow) {
        var d = MA.formDraft;
        if (!d || d.key !== _draftKey(flow)) return null;
        return d.values || null;
    }

    function _captureFormDraft(form) {
        if (!form || !MA.flow) return null;
        var values = {};
        var fields = form.querySelectorAll("[data-ma-field]");
        for (var i = 0; i < fields.length; i++) {
            var el = fields[i];
            var name = el.getAttribute("data-ma-field");
            if (!name) continue;
            var kind = el.getAttribute("data-ma-type") || "text";
            if (kind === "boolean") {
                values[name] = !!el.checked;
            } else if (kind === "multi") {
                values[name] = Array.prototype.filter.call(el.options, function (o) {
                    return o.selected;
                }).map(function (o) { return o.value; });
            } else {
                values[name] = el.value;
            }
        }
        MA.formDraft = { key: _draftKey(MA.flow), values: values };
        return MA.formDraft;
    }

    function syncPollNoteDom() {
        var note = $("maFlowNote");
        if (!note) return;
        note.textContent = MA.pollNote || "";
        note.style.display = MA.pollNote ? "" : "none";
    }

    function setPollNote(msg) {
        var text = String(msg || "");
        if (MA.pollNote === text) return;
        MA.pollNote = text;
        syncPollNoteDom();
    }

    function stopPolling() {
        if (MA.pollTimer) {
            clearInterval(MA.pollTimer);
            MA.pollTimer = null;
        }
    }

    function startPolling() {
        if (MA.pollTimer || !MA.flowId) return;
        MA.pollTimer = setInterval(pollFlow, POLL_MS);
    }

    function flowButtons(extra) {
        return '<div class="ma-actions">' + (extra || "")
            + '<button type="button" class="v2-btn ghost" id="maSetupCancel">'
            + (MA.flow && MA.flow.type === "abort" ? "关闭" : "取消添加") + "</button></div>";
    }

    function bindSetupButtons() {
        var start = $("maSetupStart");
        if (start) start.onclick = startSetup;
        var cancel = $("maSetupCancel");
        if (cancel) cancel.onclick = cancelSetup;
        var form = $("maSetupForm");
        if (form) form.onsubmit = function (ev) {
            ev.preventDefault();
            if (MA.flowBusy || MA.cancelBusy) return;
            // 提交前先把当前字段值存成草稿：POST 失败/网络错误或 HA 返回同一
            // form 带 errors 时用草稿回填；成功进入新 form/step 时草稿按键失效。
            _captureFormDraft(form);
            var data = {};
            var fields = form.querySelectorAll("[data-ma-field]");
            for (var i = 0; i < fields.length; i++) {
                var el = fields[i];
                var name = el.getAttribute("data-ma-field");
                if (!name) continue;
                var kind = el.getAttribute("data-ma-type") || "text";
                var required = el.getAttribute("data-ma-required") !== "false";
                var label = el.getAttribute("data-ma-label") || name;
                if (kind === "boolean") {
                    data[name] = !!el.checked;
                    continue;
                }
                if (kind === "multi") {
                    var picked = Array.prototype.filter.call(el.options, function (o) {
                        return o.selected;
                    }).map(function (o) { return o.value; });
                    if (required && !picked.length) {
                        toast("请选择" + label);
                        el.focus();
                        return;
                    }
                    if (picked.length || required) data[name] = picked;
                    continue;
                }
                var raw = String(el.value == null ? "" : el.value).trim();
                if (!raw) {
                    if (required) {
                        toast("请填写" + label);
                        el.focus();
                        return;
                    }
                    continue;
                }
                if (kind === "integer") {
                    var intVal = parseInt(raw, 10);
                    if (!isFinite(intVal)) {
                        toast(label + " 需要填写整数");
                        el.focus();
                        return;
                    }
                    data[name] = intVal;
                } else if (kind === "float" || kind === "number") {
                    var numVal = Number(raw);
                    if (!isFinite(numVal)) {
                        toast(label + " 需要填写数字");
                        el.focus();
                        return;
                    }
                    data[name] = numVal;
                } else {
                    data[name] = raw;
                }
            }
            advanceFlow(data);
        };
    }

    function _schemaFields(flow) {
        var ds = flow && flow.data_schema;
        if (Array.isArray(ds)) {
            return ds.filter(function (f) {
                return f && typeof f === "object" && f.name;
            });
        }
        if (ds && typeof ds === "object" && ds.name) return [ds];
        return [];
    }

    function _fieldDefault(spec) {
        if (spec && spec.default !== undefined && spec.default !== null) return spec.default;
        var desc = spec && spec.description;
        if (desc && typeof desc === "object"
                && desc.suggested_value !== undefined && desc.suggested_value !== null)
            return desc.suggested_value;
        return "";
    }

    function _fieldLabel(spec) {
        var name = String((spec && spec.name) || "");
        var known = {
            url: "Music Assistant 地址",
            host: "Music Assistant 地址",
            token: "Music Assistant 令牌",
            access_token: "Music Assistant 令牌",
            use_app: "使用 Music Assistant 加载项（推荐）"
        };
        if (known[name]) return known[name];
        if (/(^|_)(url|host|address)$/i.test(name)) return "地址（" + name + "）";
        if (/(token|key|secret|password)/i.test(name)) return "令牌（" + name + "）";
        return name;
    }

    function _fieldOptions(spec) {
        var raw = spec && (spec.options || (spec.description && spec.description.options));
        if (!Array.isArray(raw)) return [];
        return raw.map(function (o) {
            if (Array.isArray(o) && o.length >= 2)
                return { value: String(o[0]), label: String(o[1]) };
            if (o && typeof o === "object" && "value" in o)
                return { value: String(o.value),
                         label: String(o.label !== undefined ? o.label : o.value) };
            return { value: String(o), label: String(o) };
        });
    }

    function _fieldKind(spec) {
        var type = String((spec && spec.type) || "string").toLowerCase();
        if (type === "boolean" || type === "bool") return "boolean";
        if (type === "multi_select" || spec.multiple) return "multi";
        if (type === "select" || _fieldOptions(spec).length) return "select";
        if (type === "integer" || type === "int") return "integer";
        if (type === "float" || type === "number") return "number";
        var name = String((spec && spec.name) || "");
        if (type === "password" || /(token|password|secret|key)/i.test(name)) return "password";
        return "text";
    }

    function _fieldInputHtml(spec, draftValues) {
        var name = String((spec && spec.name) || "");
        var label = _fieldLabel(spec);
        var kind = _fieldKind(spec);
        var hasDraft = !!(draftValues
            && Object.prototype.hasOwnProperty.call(draftValues, name));
        var value = hasDraft ? draftValues[name] : _fieldDefault(spec);
        var required = spec.required === false ? "false" : "true";
        var attrs = ' data-ma-field="' + esc(name) + '" data-ma-type="' + kind
            + '" data-ma-required="' + required + '" data-ma-label="' + esc(label) + '"';
        if (kind === "boolean") {
            var checked = value === true || value === "true" ? " checked" : "";
            return '<div><label class="hj-field"><input type="checkbox"' + attrs + checked
                + "> " + esc(label) + "</label></div>";
        }
        var input = "";
        if (kind === "select" || kind === "multi") {
            var options = _fieldOptions(spec);
            var selectedValues = Array.isArray(value) ? value.map(String) : [String(value)];
            var hasSelected = options.some(function (o) {
                return selectedValues.indexOf(o.value) >= 0;
            });
            var placeholder = (!hasSelected && kind === "select")
                ? '<option value="' + esc(selectedValues[0]) + '" selected>'
                    + esc(selectedValues[0] || "请选择") + "</option>"
                : "";
            input = '<select' + attrs + (kind === "multi" ? " multiple" : "") + ">"
                + placeholder + options.map(function (o) {
                    return '<option value="' + esc(o.value) + '"'
                        + (selectedValues.indexOf(o.value) >= 0 ? " selected" : "") + ">"
                        + esc(o.label) + "</option>";
                }).join("") + "</select>";
        } else if (kind === "integer" || kind === "number") {
            input = '<input type="number" step="' + (kind === "integer" ? "1" : "any") + '"'
                + attrs + ' value="' + esc(value) + '">';
        } else {
            input = '<input type="' + (kind === "password" ? "password" : "text") + '"'
                + attrs + ' value="' + esc(value) + '"'
                + (kind === "password" ? ' autocomplete="off"' : "") + ">";
        }
        return '<div><label class="hj-field">' + esc(label) + "</label>" + input + "</div>";
    }

    function _renderSetupForm(flow) {
        var fields = _schemaFields(flow);
        if (!fields.length && flow.step_id === "manual") {
            fields = [{ name: "url", type: "string", required: true,
                        default: "http://127.0.0.1:8095" }];
        } else if (!fields.length && flow.step_id === "auth_manual") {
            fields = [{ name: "token", type: "string", required: true }];
        }
        var html = "";
        if (flow.step_id === "manual") {
            html += '<p class="hint">Home Assistant 要你填写 Music Assistant 地址（本机加载项通常为 '
                + '<code>http://127.0.0.1:8095</code>）。</p>';
        } else if (flow.step_id === "auth_manual") {
            html += '<p class="hint">Music Assistant 需要令牌。请粘贴 Home Assistant 或 '
                + 'Music Assistant 提供的令牌。</p>';
        } else if (!fields.length) {
            html += '<p class="hint">Home Assistant 正在等待你确认这一步'
                + (flow.step_id ? "（" + esc(flow.step_id) + "）" : "")
                + "。点继续让流程往下走。</p>";
        }
        var draftValues = _draftFor(flow);
        html += '<form id="maSetupForm" class="ma-form-row">'
            + fields.map(function (spec) {
                return _fieldInputHtml(spec, draftValues);
            }).join("")
            + '<div style="flex:0 0 auto"><button class="v2-btn primary" type="submit"'
            + (MA.flowBusy ? " disabled" : "") + ">继续</button></div></form>";
        return html;
    }

    function renderSetup() {
        var card = $("maSetupCard");
        var body = $("maSetupBody");
        if (!card || !body) return;
        var st = MA.status || {};
        var integ = st.integration || {};
        if (integ.installed) {
            card.hidden = true;
            return;
        }
        card.hidden = false;
        var flow = MA.flow;
        if (flow) {
            var html = "";
            if (flow.type === "form") {
                html += _renderSetupForm(flow);
            } else if (flow.type === "progress") {
                var names = {
                    install_app: "正在安装 Music Assistant 加载项",
                    start_app: "正在启动 Music Assistant 加载项",
                    onboarding: "正在等待 Music Assistant 完成初始设置"
                };
                html += '<div class="hint"><span class="ma-spinner"></span>'
                    + esc(names[flow.step_id] || "Home Assistant 正在安装/启动 Music Assistant")
                    + "…（首次安装可能需要几分钟，本页会自动刷新）</div>";
            } else if (flow.type === "progress_done" || flow.type === "external_step_done") {
                html += '<div class="hint"><span class="ma-spinner"></span>'
                    + "Home Assistant 已收到上一步结果，正在继续…</div>";
            } else if (flow.type === "external_step") {
                html += '<p class="hint">Music Assistant 还需要完成一次初始设置。打开下面的链接完成设置，完成后回到本页会自动继续。</p>'
                    + '<div class="ma-actions">'
                    + link(flow.url || haUrl(st.app_path || "/app/d5369777_music_assistant"),
                        "打开 Music Assistant 完成初始设置")
                    + "</div>";
            } else if (flow.type === "create_entry") {
                html += '<p class="hint">' + badge("已添加", "badge-ok")
                    + " Music Assistant 集成已添加到 HA"
                    + (flow.entry_title ? "（" + esc(flow.entry_title) + "）" : "") + "。</p>";
            } else if (flow.type === "abort") {
                html += '<p class="hint ma-error">'
                    + esc(flow.reason_text || "添加已中止")
                    + (flow.reason ? "（" + esc(flow.reason) + "）" : "") + "</p>";
            } else {
                html += '<p class="hint">当前步骤：' + esc(flow.type || "未知") + "</p>";
            }
            if (flow.errors && Object.keys(flow.errors).length) {
                html += '<div class="hint ma-warn">'
                    + esc(Object.keys(flow.errors).map(function (k) {
                        return k + ": " + flow.errors[k];
                    }).join("；")) + "</div>";
            }
            html += '<div class="hint ma-warn" id="maFlowNote" style="display:none"></div>';
            if (flow.type !== "progress" && flow.type !== "external_step"
                    && flow.type !== "create_entry") {
                html += flowButtons();
            } else if (flow.type === "progress" || flow.type === "external_step") {
                html += flowButtons();
            }
            body.innerHTML = html;
            bindSetupButtons();
            syncPollNoteDom();
            return;
        }
        if (!st.flow_checked) {
            body.innerHTML = '<div class="hint">现在还无法确认 HA 是否提供 Music Assistant 的添加流程'
                + "（HA 通道未就绪或权限不足）。请先刷新状态；仍失败时请到 HA「设备与服务」手动添加。</div>";
            return;
        }
        if (!st.flow_available) {
            body.innerHTML = '<div class="hint">Home Assistant 当前没有提供 Music Assistant 的添加流程。'
                + "请先在 HA「设置 → 设备与服务 → 添加集成」里搜索 Music Assistant 并添加。</div>";
            return;
        }
        body.innerHTML = '<p class="hint">还没有添加 Music Assistant。点下面的按钮，Home Assistant 会自动'
            + "检查并安装/启动 Music Assistant 加载项，再把集成添加到本机（只需操作一次）。</p>"
            + '<div class="ma-actions"><button type="button" class="v2-btn primary" id="maSetupStart"'
            + (MA.flowBusy ? " disabled" : "") + ">安装并添加 Music Assistant</button></div>";
        bindSetupButtons();
    }

    function handleFlow(res) {
        if (!res || res.ok === false) {
            var transient = !!(res && res.code === "ha_unavailable");
            var msg = (res && (res.error || res.message)) || "Music Assistant 添加流程失败";
            if (transient && MA.flow) {
                // 瞬时 HA 不可用：保留流程与草稿；表单直接按草稿回填，进度类继续轮询。
                setPollNote(msg);
                if (MA.flow.type !== "form" && MA.flowId && !MA.pollTimer) startPolling();
                renderSetup();
                return;
            }
            var body = $("maSetupBody");
            if (body) {
                body.innerHTML = '<div class="hint ' + (transient ? "ma-warn" : "ma-error") + '">'
                    + esc(msg) + "</div>"
                    + flowButtons();
                bindSetupButtons();
            }
            toast(msg);
            return;
        }
        if (res.already) {
            clearFlow();
            toast(res.message || "Music Assistant 已经添加过了");
            refreshMusicStatus();
            return;
        }
        var flow = res.flow;
        if (!flow) {
            toast("HA 没有返回 Music Assistant 添加流程");
            return;
        }
        var prevKey = MA.flow ? _draftKey(MA.flow) : "";
        if (flow.flow_id && flow.flow_id !== MA.flowId) MA.flowStartedAt = Date.now();
        if (!MA.flowStartedAt) MA.flowStartedAt = Date.now();
        MA.flowId = flow.flow_id || MA.flowId;
        MA.flow = flow;
        if (prevKey !== _draftKey(flow)) MA.formDraft = null;
        setPollNote("");
        saveFlow();
        if (flow.type === "form") stopPolling();
        if (flow.type === "form" && flow.step_id === "on_supervisor"
                && MA.autoAdvanced !== flow.flow_id) {
            MA.autoAdvanced = flow.flow_id;
            advanceFlow({ use_app: true });
            return;
        }
        if (flow.type === "progress" || flow.type === "external_step"
                || flow.type === "progress_done" || flow.type === "external_step_done") startPolling();
        if (flow.type === "create_entry") {
            stopPolling();
            MA.flow = flow;
            saveFlow();
            toast("Music Assistant 集成已添加");
            refreshMusicStatus();
        }
        if (flow.type === "abort") {
            stopPolling();
            if (flow.reason === "already_configured") {
                clearFlow();
                refreshMusicStatus();
                return;
            }
            saveFlow();
        }
        renderSetup();
    }

    async function advanceFlow(data) {
        if (MA.flowBusy || MA.cancelBusy || !MA.flowId) return;
        var fid = MA.flowId;
        var epoch = ++MA.flowEpoch;
        MA.flowBusy = true;
        var res = null;
        try {
            res = await post(setupUrl("/api/music/setup/advance"), {
                flow_id: MA.flowId, data: data || {}
            }, { timeoutMs: 35000 });
        } catch (e) {
            toast("推进添加流程失败：" + e.message);
        } finally {
            MA.flowBusy = false;
        }
        if (MA.flowId !== fid || MA.flowEpoch !== epoch) {
            renderSetup();
            return;
        }
        // v1.7.28：HA 在推进表单/提交时明确 404（流程已被重启/他处取消）——
        // 清掉本地死流程并回收状态，不再把用户永久困在旧表单里。
        if (res && res.code === "flow_missing") {
            clearFlow();
            toast("添加流程已结束或不存在");
            refreshMusicStatus();
            return;
        }
        // HA 返回明确失败（非瞬时 ha_unavailable）：表单保留并按草稿回填，允许直接重试。
        if (res && res.ok === false && MA.flow && MA.flow.type === "form"
                && res.code !== "flow_missing" && res.code !== "ha_unavailable") {
            setPollNote((res.error || res.message) || "推进添加流程失败，请稍后重试");
            renderSetup();
            toast("推进添加流程失败：" + ((res.error || res.message) || "请稍后重试"));
            return;
        }
        if (res) handleFlow(res);
        else renderSetup();
    }

    async function startSetup() {
        if (MA.flowBusy || MA.cancelBusy) return;
        var epoch = ++MA.flowEpoch;
        MA.flowBusy = true;
        MA.autoAdvanced = "";
        renderSetup();
        var res = null;
        try {
            res = await post(setupUrl("/api/music/setup/start"), {}, { timeoutMs: 25000 });
        } catch (e) {
            toast("启动添加流程失败：" + e.message);
        } finally {
            MA.flowBusy = false;
        }
        if (MA.flowEpoch !== epoch) {
            renderSetup();
            return;
        }
        if (res) handleFlow(res);
        else renderSetup();
    }

    async function cancelSetup() {
        // abort 流程已经是 HA 侧终态：这里的「关闭」只清本地记录，绝不 DELETE。
        if (MA.flow && MA.flow.type === "abort") {
            clearFlow();
            renderSetup();
            return;
        }
        if (MA.cancelBusy) return;
        var flowId = MA.flowId;
        if (!flowId) {
            clearFlow();
            renderSetup();
            return;
        }
        MA.cancelBusy = true;
        var epoch = ++MA.flowEpoch;
        // 取消请求在途先停轮询（并让在途 poll 的响应因 epoch 变化被丢弃）。
        stopPolling();
        var res = null;
        var err = null;
        try {
            res = await post(setupUrl("/api/music/setup/cancel"), { flow_id: flowId }, { timeoutMs: 20000 });
        } catch (e) {
            err = e;
        }
        MA.cancelBusy = false;
        if (MA.flowEpoch !== epoch) return;
        if (res && res.code === "flow_missing") {
            clearFlow();
            toast("添加流程已结束或不存在");
            refreshMusicStatus();
            return;
        }
        if (res && res.ok) {
            clearFlow();
            toast("已取消 Music Assistant 添加");
            refreshMusicStatus();
            return;
        }
        var detail = (err && err.message)
            || (res && (res.error || res.message))
            || "后端未确认取消";
        toast("取消 Music Assistant 添加失败：" + detail);
        if (MA.flowId === flowId) {
            // 失败保留流程；进度类恢复轮询，表单步骤不恢复轮询。
            if ((!MA.flow || MA.flow.type !== "form") && !MA.pollTimer) startPolling();
            renderSetup();
        }
    }

    async function pollFlow() {
        if (!MA.flowId || MA.flowBusy || MA.pollBusy) return;
        if (Date.now() - (MA.flowStartedAt || Date.now()) > MAX_POLL_MS) {
            stopPolling();
            toast("Music Assistant 添加流程超时，请刷新状态后重试");
            return;
        }
        var fid = MA.flowId;
        var epoch = MA.flowEpoch;
        MA.pollBusy = true;
        try {
            var res = await api(setupUrl("/api/music/setup/flow?flow_id=" + encodeURIComponent(fid)),
                { timeoutMs: 20000 });
            if (MA.flowId !== fid || MA.flowBusy || MA.flowEpoch !== epoch) return;
            if (!res || res.ok === false) {
                if (res && res.code === "flow_missing") {
                    stopPolling();
                    var had = MA.flowId;
                    MA.flowId = "";
                    MA.flow = null;
                    MA.autoAdvanced = "";
                    MA.formDraft = null;
                    MA.pollNote = "";
                    saveFlow();
                    // 流程可能已经由 HA 完成（外部步骤后在后台继续）
                    var st = await api("/api/music/status", { timeoutMs: 20000 });
                    if (MA.flowId || MA.flowBusy || MA.flowEpoch !== epoch) return;
                    MA.status = st;
                    renderStatus(st);
                    renderSetup();
                    renderPlayers(st);
                    if (!(st && st.integration && st.integration.installed)) {
                        toast("Music Assistant 添加流程已结束，但集成仍未添加");
                    }
                    if (had) saveFlow();
                    return;
                }
                if (res && res.code === "ha_unavailable") {
                    // 瞬时 HA 不可用（可重试）：保留 flow 与轮询，
                    // 只更新一次非刷屏提示；绝不清理流程或停掉轮询。
                    setPollNote((res.message || res.error) || "Home Assistant 暂时不可用，正在重试…");
                    startPolling();
                    return;
                }
                return;
            }
            var flow = res.flow;
            if (!flow) return;
            var prev = MA.flow && (MA.flow.type + ":" + (MA.flow.step_id || ""));
            var now = flow && (flow.type + ":" + (flow.step_id || ""));
            var prevKey = MA.flow ? _draftKey(MA.flow) : "";
            MA.flow = flow;
            if (prevKey !== _draftKey(flow)) MA.formDraft = null;
            setPollNote("");
            if (flow.type === "create_entry") {
                stopPolling();
                MA.flowId = flow.flow_id || MA.flowId;
                saveFlow();
                toast("Music Assistant 集成已添加");
                refreshMusicStatus();
            } else if (flow.type === "abort") {
                stopPolling();
                if (flow.reason === "already_configured") {
                    clearFlow();
                    refreshMusicStatus();
                    return;
                }
                saveFlow();
            } else if (flow.type === "form" && flow.step_id === "on_supervisor"
                    && MA.autoAdvanced !== flow.flow_id) {
                MA.autoAdvanced = flow.flow_id;
                advanceFlow({ use_app: true });
                return;
            } else if (flow.type === "progress" || flow.type === "external_step"
                    || flow.type === "progress_done" || flow.type === "external_step_done") {
                // 页面刷新后恢复的流程：继续按 2s 轮询，直到 create_entry/abort
                startPolling();
            } else if (flow.type === "form") {
                // 手动表单需要用户填写；停止轮询，避免每 2s 重绘冲掉输入
                stopPolling();
            }
            if (prev !== now || flow.type === "progress") renderSetup();
        } catch (e) {
            // 轮询网络抖动：保持计时器，下一轮再试；状态文案不闪错
        } finally {
            MA.pollBusy = false;
        }
    }

    /* ── 音乐设置（保存/默认端点） ─────────────────────────────── */
    function musicSettingsReady() {
        if (typeof window === "undefined" || typeof window.v2SettingsReady !== "function") return true;
        return !!window.v2SettingsReady();
    }

    function collectMusic() {
        if (!musicSettingsReady()) {
            toast("设置尚未加载完成，请稍后再试");
            return undefined;
        }
        if (typeof _maCollect !== "function") return undefined;
        var map = _maCollect();
        if (map === undefined) return undefined;
        var sel = $("music_player");
        var wait = $("music_wait");
        return {
            player_entity: sel ? sel.value.trim() : "",
            area_entities: map,
            expect_wait_note: !!(wait && wait.checked)
        };
    }

    async function saveMusicSettings(showToast) {
        if (!musicSettingsReady()) {
            toast("设置尚未加载完成，请稍后再试");
            return false;
        }
        var music = collectMusic();
        if (music === undefined) return false;
        var btn = $("saveMusicBtn");
        if (btn && btn.disabled) return false;
        if (btn) btn.disabled = true;
        try {
            await post("/api/settings", { music: music });
            if (MA.status) {
                MA.status.music = Object.assign({}, MA.status.music || {}, music);
                try { renderPlayers(MA.status); } catch (e) { /* 状态卡重绘失败不影响保存回执 */ }
            }
            if (showToast) toast("音乐设置已保存并即时生效");
            var msg = $("saveMusicMsg");
            if (msg) msg.textContent = "✓ " + new Date().toLocaleTimeString();
            return true;
        } catch (e) {
            toast("保存音乐设置失败：" + e.message);
            return false;
        } finally {
            if (btn) btn.disabled = !musicSettingsReady();
        }
    }

    async function setDefaultEndpoint(entityId) {
        if (MA.loading) return;
        var sel = $("music_player");
        if (!sel) return;
        var exists = Array.prototype.some.call(sel.options, function (o) {
            return o.value === entityId;
        });
        if (!exists) sel.add(new Option(entityId + "（Music Assistant）", entityId));
        sel.value = entityId;
        var ok = await saveMusicSettings(true);
        if (ok) refreshMusicStatus();
    }

    /* ── 状态刷新 ─────────────────────────────────────────────── */
    async function refreshMusicStatus(showMsg) {
        if (MA.loading) return;
        MA.loading = true;
        var msg = $("maStatusMsg");
        if (msg) msg.textContent = "正在检查…";
        try {
            var j = await api("/api/music/status", { timeoutMs: 25000 });
            MA.status = j;
            renderStatus(j);
            renderPlayers(j);
            if (j && j.integration && j.integration.loaded && MA.flowId) {
                // 集成已经在 HA 中加载：旧流程记录不再需要
                stopPolling();
                MA.flowId = "";
                MA.flow = null;
                saveFlow();
            }
            renderSetup();
            if (msg) msg.textContent = "已检查 " + new Date().toLocaleTimeString();
            if (showMsg) toast("Music Assistant 状态已刷新");
        } catch (e) {
            MA.status = { ok: false, error: "状态读取失败：" + e.message };
            renderStatus(MA.status);
            renderPlayers(MA.status);
            if (msg) msg.textContent = "读取失败";
            if (showMsg) toast("状态读取失败：" + e.message);
        } finally {
            MA.loading = false;
        }
    }

    function init() {
        loadFlow();
        var refresh = $("maStatusRefresh");
        if (refresh) refresh.onclick = function () { refreshMusicStatus(true); };
        var save = $("saveMusicBtn");
        if (save) save.onclick = function () { saveMusicSettings(true); };
        // 初始页签就是「音乐」时由 v2.js 的 setTopTab 调 refreshMusicTab；
        // 其余情况在点进音乐页签时再拉状态，避免概览页多发请求。
        window.refreshMusicTab = function () {
            refreshMusicStatus();
            if (typeof refreshMusicPanel === "function") refreshMusicPanel();
            if (MA.flowId && !MA.pollTimer) pollFlow();
        };
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", init);
    } else {
        init();
    }
})();
