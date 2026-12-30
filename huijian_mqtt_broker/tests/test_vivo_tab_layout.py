# -*- coding: utf-8 -*-
"""v2.8.4：「vivo智慧生活」页签（Web + vivohomebridge）静态契约。

服务端 API 由同批的 vivo_home_agent.py 提供（基路径 /api/vivo/）；这里只钉前端：
页签位置/接线、oc-* 组件复用、端点与按钮文案、DOM XSS 转义、请求超时预算、弹窗
列表/二维码样式。真实状态机行为见 test_vivo_ui_behavior.py（Node VM 真跑）。
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WWW = ROOT / "www"
INDEX = (WWW / "index.html").read_text(encoding="utf-8")
CSS = (WWW / "css" / "vivo-life.css").read_text(encoding="utf-8")
JS = (WWW / "js" / "vivo-life.js").read_text(encoding="utf-8")
HUAWEI_JS = (WWW / "js" / "huawei-life.js").read_text(encoding="utf-8")
HUAWEI_CSS = (WWW / "css" / "huawei-life.css").read_text(encoding="utf-8")
HUIJIAN_JS = (WWW / "js" / "huijian.js").read_text(encoding="utf-8")
RULE_SH = (ROOT / "run.sh").read_text(encoding="utf-8")
INGRESS = (ROOT / "ingress.conf").read_text(encoding="utf-8")

NGINX_VIVO_READ_TIMEOUT_MS = 150_000


def _extract(name: str, src: str) -> str:
    """按花括号配平取出 function name(...) { ... } 全文（用于函数体断言）。"""
    pat = re.compile(r"(?:async\s+)?function\s+" + re.escape(name) + r"\s*\(")
    hits = [m.start() for m in pat.finditer(src)]
    assert len(hits) == 1, f"{name} 出现 {len(hits)} 次"
    i = hits[0]
    j = src.index("{", i)
    depth = 0
    for k in range(j, len(src)):
        if src[k] == "{":
            depth += 1
        elif src[k] == "}":
            depth -= 1
            if depth == 0:
                return src[i:k + 1]
    raise AssertionError(f"{name} 花括号不配平")


# ---------------------------------------------------------------------------
# 页签位置 / 资源加载
# ---------------------------------------------------------------------------


def test_vivo_tab_is_between_apple_and_weapp_and_resources_are_loaded():
    nav = INDEX[INDEX.index('<nav class="top-tabs"'):INDEX.index("</nav>")]
    assert 'id="tabVivo"' in nav
    assert 'data-top-tab="vivo"' in nav
    assert 'aria-controls="vivoPanel"' in nav
    assert 'role="tab"' in nav
    assert ">vivo<span class=\"top-tab-beta\">Beta</span></button>" in nav
    assert nav.index('id="tabApple"') < nav.index('id="tabVivo"') < nav.index('id="tabWeapp"')
    # 旧页签全部保留
    for tab in ("tabHome", "tabHuawei", "tabTuya", "tabApple", "tabWeapp"):
        assert f'id="{tab}"' in nav, f"旧页签 {tab} 丢失"

    assert 'id="vivoPanel"' in INDEX
    assert 'aria-labelledby="tabVivo"' in INDEX
    assert 'id="vivoRoot"' in INDEX
    assert "正在加载「vivo智慧生活」" in INDEX
    # 新静态资源带版本 query；vivo-life.js 必须排在 huawei-life.js/huijian.js 之后
    assert 'css/vivo-life.css?v=2.12.0"' in INDEX
    assert 'js/vivo-life.js?v=2.12.0"' in INDEX
    assert INDEX.index('js/huijian.js?v=2.12.0"') < INDEX.index('js/vivo-life.js?v=2.12.0"')
    assert INDEX.index('js/huawei-life.js?v=2.12.0"') < INDEX.index('js/vivo-life.js?v=2.12.0"')
    assert INDEX.index('css/huawei-life.css?v=2.12.0"') < INDEX.index('css/vivo-life.css?v=2.12.0"')


def test_vivo_tab_is_wired_into_shared_switch_tab_and_refresh_hooks():
    switch_fn = _extract("switchTab", HUAWEI_JS)
    assert "tab === 'vivo'" in switch_fn
    assert "classList.toggle('tab-vivo', isVivo)" in switch_fn
    assert "getElementById('vivoPanel')" in switch_fn
    assert "['tabVivo', 'vivo']" in switch_fn
    assert "window.VivoLife" in switch_fn
    assert "window.VivoLife.refresh" in switch_fn
    assert "switchTab('vivo')" in HUAWEI_JS
    assert "getElementById('tabVivo')" in HUAWEI_JS

    # huijian.js：页头刷新按钮与后台切回都路由到 VivoLife.refresh()
    refresh_fn = _extract("refreshActiveTab", HUIJIAN_JS)
    assert "classes.contains('tab-vivo')" in refresh_fn
    assert "window.VivoLife" in refresh_fn
    assert "window.VivoLife.refresh" in refresh_fn
    kick_fn = _extract("kickOnReturn", HUIJIAN_JS)
    assert "classes.contains('tab-vivo')" in kick_fn
    assert "refreshActiveTab" in kick_fn

    # 页签隐藏只改 body.tab-*，不动已有页签 DOM
    assert "body.tab-vivo .layout" in CSS
    assert "body.tab-vivo #statusCard" in CSS
    assert "body.tab-vivo #roomBar" in CSS
    assert ".vivo-wrap[hidden]" in CSS
    assert ".vivo-root" in CSS
    # 避免顶部页签被压成竖排的既有规则没被本页 CSS 破坏
    assert ".top-tabs" not in CSS
    assert ".top-tab " not in CSS


# ---------------------------------------------------------------------------
# 复用 oc-* 组件 / 自有增量
# ---------------------------------------------------------------------------


def test_vivo_reuses_oc_components_from_huawei_life_css():
    for cls in (
        "oc-hero", "oc-card", "oc-loading", "oc-spinner", "oc-device", "oc-check",
        "oc-check-row", "oc-switch-row", "oc-kv-row", "oc-chip", "oc-bullets",
        "oc-warn", "oc-error-title", "oc-modal-root", "oc-modal-panel",
        "oc-modal-mask", "oc-modal-body", "oc-modal-foot", "oc-empty", "oc-btnrow",
    ):
        assert f".{cls}" in HUAWEI_CSS, f"huawei-life.css 缺少通用样式 .{cls}"
        assert cls in JS, f"vivo-life.js 未复用 .{cls}"

    # 自有增量只负责页签布局/二维码/选择列表
    assert ".vivo-qr-box" in CSS and "background: #fff" in CSS
    assert ".vivo-device-list" in CSS
    assert "max-height" in CSS and "overflow-y: auto" in CSS
    assert "grid-template-columns: repeat(2, minmax(0, 1fr))" in CSS
    assert ".vivo-device-row[hidden] { display: none !important; }" in CSS
    assert "@media (max-width: 640px)" in CSS
    mobile = CSS[CSS.index("@media (max-width: 640px)"):]
    assert "grid-template-columns: 1fr" in mobile
    assert "grid-template-columns: repeat(2" in CSS[:CSS.index("@media (max-width: 640px)")]


def test_vivo_html_structure_semantics():
    assert 'id="vivoPanel"' in INDEX
    # 面板挂在 #vivoPanel 下，复用 oc-wrap 与 oc-root
    panel = INDEX[INDEX.index('id="vivoPanel"'):]
    assert 'class="oc-wrap vivo-wrap"' in INDEX
    assert 'class="oc-root vivo-root"' in INDEX
    assert 'id="vivoRoot"' in panel


# ---------------------------------------------------------------------------
# API 端点 / 方法 / 请求头
# ---------------------------------------------------------------------------


def test_vivo_calls_own_agent_and_all_contract_endpoints():
    assert "INGRESS_BASE + 'api/vivo/'" in JS
    assert "api/oneconnect/" not in JS
    assert "api/tuya/" not in JS
    assert "api/apple-home/" not in JS
    assert "'X-Huijian-UI': '1'" in JS
    assert "cache: 'no-store'" in JS

    for endpoint in (
        "status", "enabled", "install", "sync", "restart/ack", "integration/add",
        "options/start", "options/poll?flow_id=", "options/save", "options/cancel",
    ):
        assert "request('" + endpoint in JS, f"缺少 API 端点 {endpoint}"

    # 写请求方法与关键参数
    assert "method: 'POST', body: { enabled: !!want }" in JS
    assert "body: { confirm: true }, timeout: TIMEOUTS.install" in JS
    assert "body: { confirm: true }, timeout: TIMEOUTS.sync" in JS
    assert "body: { confirm: true }, timeout: TIMEOUTS.integrationAdd" in JS
    assert "body: { entry_id: entry.entry_id, fresh: true }" in JS
    assert "body: { flow_id: flowId, entry_id: entryId, entity_ids: ids }" in JS
    assert "method: 'POST',\n                    body: { flow_id: flowId }," in JS
    assert "request('restart/ack', { method: 'POST', body: {}, timeout: TIMEOUTS.restartAck })" in JS


def test_vivo_never_persists_secrets_or_uses_other_agents():
    for forbidden in ("localStorage", "sessionStorage", "document.cookie", "IndexedDB"):
        assert forbidden not in JS, f"vivo-life.js 不应使用 {forbidden}"
    # 不把 vivo 账号/密码/二维码当 cookie 或 query 之外的东西保存
    for forbidden in ("api/oneconnect/", "api/tuya/", "api/apple-home/", "device_secret"):
        assert forbidden not in JS


# ---------------------------------------------------------------------------
# 文案 / 按钮 / 确认门
# ---------------------------------------------------------------------------


def test_vivo_page_copy_and_buttons_cover_required_flows():
    for text in (
        "VIVO SMART LIFE · VIVOHOMEBRIDGE",
        "vivo智慧生活",
        "vivohomebridge",
        "Apache-2.0",
        "内置官方快照",
        "上游官方快照",
        "重启 Home Assistant",
        "默认关闭",
        "开启前本页只做只读检测",
        "不会写入任何配置",
        "第三方",
        "云端账号",
        "未创建",
        "已创建 · 已绑定",
        "已创建 · 未绑定",
        "已绑定",
        "未绑定",
        "未安装",
        "当前同步设备数",
        "我已重启 HA，清除提示",
        "同步内置快照…",
        "从内置快照安装…",
        "添加 vivohomebridge 集成…",
        "扫码绑定 vivo 智慧生活…",
        "管理同步设备…",
        "打开 HA 集成页面",
        "重新获取二维码",
        "全选当前筛选",
        "清空",
        "保存并同步 ",
        "我已知悉风险并同意添加",
        "vivo 智慧生活 App（≥ 6.0）",
        "每 2 秒",
        "正在等待手机确认",
    ):
        assert text in JS, f"缺少文案/按钮：{text}"
    # 风险说明：第三方 + 云端/账号绑定 + 开启前只读
    disclaimer = _extract("disclaimerHtml", JS)
    assert "第三方" in disclaimer and "云端账号" in disclaimer
    assert "不会写入任何配置" in disclaimer
    assert 'data-vivo-change="enabled"' in disclaimer
    # 启用开关默认关闭：只有 status.enabled 时才 checked
    assert "(s.enabled ? ' checked' : '')" in disclaimer

    # 三个确认弹窗都有确认勾选；未勾选时仅 UI 按钮 disabled，逻辑里也二次拦截
    for change in ("install-confirm", "sync-confirm", "add-confirm"):
        assert f'data-vivo-change="{change}"' in JS
    assert "if (!S.installConfirm || S.modalBusy || S.busy) return;" in JS
    assert "if (!S.syncConfirm || S.modalBusy || S.busy) return;" in JS
    assert "if (!S.addConfirm || S.modalBusy || S.busy) return;" in JS
    assert "if (!result || result.ok === false) throw apiErrorFromResult(result);" in JS

    # 校验：确认勾选只在用户点击时更新，不触发整弹窗重绘
    change_fn = _extract("onModalChange", JS)
    assert "updateConfirmButton('confirm-install'" in change_fn
    assert "updateConfirmButton('confirm-sync'" in change_fn
    assert "updateConfirmButton('confirm-add'" in change_fn


def test_vivo_integration_state_and_error_fields_use_contract_names():
    # 后端 status() 实际返回字段（vivo_home_agent.py）：
    for field in (
        "enabled", "ha_version", "ha_version_ok", "min_ha_version", "ha_api_ok",
        "ha_api_error", "bridge", "installed", "version", "vendor_available",
        "vendor_version", "update_available", "vendor_matches_installed",
        "config_flow_ready", "config_flow_error", "restart_pending", "entries",
        "entry_id", "title", "bound", "selected_count", "selected",
    ):
        assert field in JS, f"前端没有读取契约字段 {field}"
    # 配置流程错误、HA API 错误、重启提示、版本不一致都有独立提示
    assert "b.config_flow_error" in JS
    assert "s.ha_api_error" in JS
    assert "b.restart_pending" in JS
    assert "b.update_available" in JS
    assert "vendor_matches_installed === false" in JS


# ---------------------------------------------------------------------------
# 弹窗 / 轮询 / 取消语义（静态）
# ---------------------------------------------------------------------------


def test_vivo_modal_singleton_and_poll_generation_guards():
    init_fn = _extract("init", JS)
    assert "host.id = 'vivoModalRoot'" in init_fn
    assert "host.className = 'oc-modal-root'" in init_fn
    assert "host.hidden = true" in init_fn
    assert "document.body.appendChild(host)" in init_fn
    # 单例：重复 init 直接返回
    assert "if (S.initialized) return;" in init_fn
    assert "_modalShown" in JS
    host_modal = _extract("renderModal", JS)
    assert "if (!force && sig === S._modalSig && S._modalShown) return;" in host_modal

    stop_poll = _extract("stopPoll", JS)
    assert "S.pollGen += 1" in stop_poll
    assert "clearTimeout(S.pollTimer)" in stop_poll
    poll_fn = _extract("pollFlow", JS)
    assert "if (gen !== S.pollGen || S.modal !== 'bind' || S.flowId !== flowId) return;" in poll_fn
    assert "renderModal()" in poll_fn
    assert "handleFlowExpired(e)" in poll_fn
    # 二维码状态未变时不重建 DOM：签名包含 qrDataUrl / qrAvailable
    sig_fn = _extract("modalSignature", JS)
    assert "S.qrDataUrl" in sig_fn and "S.qrAvailable" in sig_fn
    assert "S.pollError" in sig_fn

    # 关闭必须 await options/cancel；失败保留弹窗/flow，并恢复轮询
    close_fn = _extract("closeModal", JS)
    assert "await request('options/cancel'" in close_fn
    assert "if (!S.modal || S.modalBusy) return;" in close_fn
    assert "取消失败：" in close_fn
    assert "绑定流程仍保留" in close_fn
    assert "beginPoll()" in close_fn
    assert "flow_expired" in close_fn

    # Esc / 遮罩关闭都被 modalBusy 拦住（只有非 busy 时才 closeModal）
    assert "if (event.key === 'Escape' && S.modal && !S.modalBusy) closeModal();" in JS
    assert 'data-vivo-action="close-modal"' in JS
    # 保存/重开都先停 poll
    save_fn = _extract("saveBindOptions", JS)
    assert "stopPoll();" in save_fn
    assert "await request('options/save'" in save_fn
    assert "timeout: TIMEOUTS.save" in save_fn
    start_fn = _extract("startBind", JS)
    assert "clearFlowState();" in start_fn
    assert "stopPoll()" in start_fn or "beginPoll()" in start_fn


def test_vivo_select_list_edits_do_not_rebuild_modal():
    change_fn = _extract("onModalChange", JS)
    device_branch = change_fn[change_fn.index("kind === 'device'"):]
    assert "updateSelectUi()" in device_branch
    assert "renderModal" not in device_branch
    assert "syncDeviceSelectionUi" not in device_branch  # 单个勾选只改自己，不遍历/重绘
    input_fn = _extract("onModalInput", JS)
    assert "applyFilterUi()" in input_fn
    assert "renderModal" not in input_fn
    assert "S.filter = target.value" in input_fn

    # 筛选/全选只作用于当前筛选结果；清空清掉全部已选
    select_all = _extract("selectAllFiltered", JS)
    assert "filteredOptions().forEach" in select_all
    assert "S.selected.add" in select_all
    clear_fn = _extract("clearSelected", JS)
    assert "S.selected = new Set()" in clear_fn
    # 已选计数与保存按钮原地更新
    update_fn = _extract("updateSelectUi", JS)
    assert "document.getElementById('vivoSelectedCount')" in update_fn
    assert "document.getElementById('vivoSaveBtn')" in update_fn
    assert "btn.textContent = S.modalBusy ? '正在保存并同步…' : ('保存并同步 ' + S.selected.size + ' 台')" in update_fn
    assert "btn.disabled = S.modalBusy || S.selected.size === 0" in update_fn

    body = _extract("selectBodyHtml", JS)
    assert "data-vivo-change=\"device\"" in body
    assert "data-vivo-value=" in body
    assert "data-vivo-row=" in body
    assert "id=\"vivoDeviceSearch\"" in body
    assert "id=\"vivoSelectedCount\"" in body
    assert "id=\"vivoSaveBtn\"" not in body  # 保存按钮在 footer，随 modal 结构统一渲染


def test_vivo_flow_expired_and_save_failure_paths():
    expired = _extract("handleFlowExpired", JS)
    assert "clearFlowState();" in expired
    assert "S.modal = 'bind'" in expired
    assert "重新获取二维码" in expired
    save_fn = _extract("saveBindOptions", JS)
    assert "if (e && e.code === 'flow_expired')" in save_fn
    assert "handleFlowExpired(e)" in save_fn
    assert "S.modalError = e.message || String(e);" in save_fn
    assert "e && e.code === 'options_save_timeout'" in save_fn
    timeout_branch = save_fn[save_fn.index("options_save_timeout"):]
    assert "S.modal = null;" in timeout_branch
    assert "await refreshAfterWrite();" in timeout_branch
    # 普通保存失败保留 flow/选择，flow_expired 才清 flow
    catch_block = save_fn[save_fn.index("} catch (e) {"):]
    assert "clearFlowState();" not in catch_block.split("handleFlowExpired")[0]
    # 保存成功：关闭弹窗、toast、refreshAfterWrite
    success = save_fn[:save_fn.index("} catch (e) {")]
    assert "S.modal = null;" in success
    assert "toast(" in success
    assert "await refreshAfterWrite();" in success


def test_vivo_poll_retries_transient_errors_but_stops_on_terminal_flow_errors():
    poll_fn = _extract("pollFlow", JS)
    fatal = poll_fn[poll_fn.index("var fatalPoll"):poll_fn.index("if (e && fatalPoll[e.code])")]
    assert "options_poll_failed: true" not in fatal  # 短暂读失败走默认重试分支
    assert "flow_expired: true" in fatal
    assert "vivo_network_error: true" in fatal
    assert "flow_network_error: true" in fatal
    assert "flow_aborted: true" in fatal
    assert "options_flow_failed: true" in fatal
    assert "handleFlowExpired(e)" in poll_fn


# ---------------------------------------------------------------------------
# 并发刷新语义
# ---------------------------------------------------------------------------


def test_vivo_shared_refresh_promise_and_refresh_after_write():
    refresh_fn = _extract("refresh", JS)
    assert "if (!_refreshPromise)" in refresh_fn
    assert "_refreshPromise = refreshOnce().finally(function () { _refreshPromise = null; });" in refresh_fn
    after = _extract("refreshAfterWrite", JS)
    assert "var pending = _refreshPromise;" in after
    assert "pending.then(function () { return refresh(); }, function () { return refresh(); })" in after
    # 每个写操作成功/失败后都刷新（不再直接调用 refresh() 抢先）
    for fn_name in ("setEnabled", "ackRestart", "confirmInstall", "confirmSync",
                    "confirmAddIntegration", "saveBindOptions"):
        fn = _extract(fn_name, JS)
        if fn_name in ("setEnabled", "ackRestart", "confirmInstall", "confirmSync",
                       "confirmAddIntegration", "saveBindOptions"):
            assert "await refreshAfterWrite();" in fn, f"{fn_name} 写后没有 refreshAfterWrite()"
    # 写成功前先更新前端状态（关闭弹窗）再刷新，避免旧快照重开弹窗
    install_fn = _extract("confirmInstall", JS)
    success = install_fn[:install_fn.index("} catch (e) {")]
    assert success.index("S.modal = null;") < success.index("await refreshAfterWrite();")


# ---------------------------------------------------------------------------
# DOM XSS 守卫
# ---------------------------------------------------------------------------


def test_vivo_escapes_server_strings_and_avoids_raw_html_sinks():
    assert "function esc(value)" in JS
    for repl in ("&amp;", "&lt;", "&gt;", "&quot;", "&#39;"):
        assert repl in JS
    for sink in ("insertAdjacentHTML", "outerHTML", "document.write", "eval(", "new Function"):
        assert sink not in JS, f"发现危险 HTML 注入面：{sink}"

    # innerHTML 只允许写入本文件拼好的 html 字符串或清空；没有直接把服务端字段拼进去
    inches = re.findall(r"\.innerHTML\s*=\s*([^;]+);", JS, flags=re.S)
    assert inches, "未找到 innerHTML 赋值"
    for expr in inches:
        compact = re.sub(r"\s+", " ", expr).strip()
        assert compact == "html" or compact == "''" or compact.startswith("'' +"), (
            f"意外的 innerHTML 右值（应只写入本地拼装的 HTML）：{compact[:80]}"
        )

    # 服务端字段必须经 esc() 进入 HTML
    for expr in (
        "esc(title)",
        "esc(S.modalError)",
        "esc(S.error)",
        "esc(S.pollError)",
        "esc(opt.label || opt.value)",
        "esc(opt.value)",
        "esc(hay)",
        "esc(S.filter)",
        "esc(entry.title || entry.entry_id || 'vivohomebridge')",
        "esc(entityId)",
        "esc(name)",
        "esc(b.config_flow_error)",
        "esc(b.vendor_version || '?')",
        "esc(b.version || '?')",
        "esc(s.ha_version || '未知')",
        "esc(s.min_ha_version || '未知')",
        "esc(haError)",
        "esc(restartNoticeText(b.restart_pending))",
    ):
        assert expr in JS, f"服务端字段未转义：{expr}"

    # 二维码 data URL 只允许 data:image/*;base64，且 src 仍经 esc()
    assert "function safeQrUrl(url)" in JS
    assert r"/^data:image\/[a-zA-Z0-9.+-]+;base64,/" in JS
    assert "'<div class=\"vivo-qr-box\"><img class=\"vivo-qr-img\" src=\"' + esc(qrUrl)" in JS
    assert '<img src=qr_data_url' not in JS

    # 服务端字段在 JS 里只做逻辑判断（非 HTML 拼接）时也不出现裸加号拼接进模板
    raw_html_assign = re.compile(r"innerHTML\s*=\s*[^;]*\+\s*(?:S\.status|entry|opt|item|result)\b")
    assert not raw_html_assign.search(JS)


# ---------------------------------------------------------------------------
# 超时预算（全部 < nginx 150s）
# ---------------------------------------------------------------------------


def test_vivo_frontend_timeout_budgets_stay_under_nginx():
    block = re.search(r"var TIMEOUTS = \{([\s\S]*?)\};", JS)
    assert block, "未找到 TIMEOUTS"
    values = {k: int(v) for k, v in re.findall(r"(\w+):\s*(\d+)", block.group(1))}
    assert values == {
        "status": 60000,
        "optionsStart": 90000,
        "poll": 25000,
        "save": 90000,
        "cancel": 20000,
        "install": 60000,
        "sync": 60000,
        "integrationAdd": 90000,
        "enabled": 15000,
        "restartAck": 20000,
    }
    assert all(0 < v < NGINX_VIVO_READ_TIMEOUT_MS for v in values.values())
    assert max(values.values()) == 90_000

    # 契约要求的每个端点都绑定了 TIMEOUTS.*，没有漏用默认 30s
    endpoint_timeouts = {
        "request('status'": "TIMEOUTS.status",
        "request('enabled'": "TIMEOUTS.enabled",
        "request('install'": "TIMEOUTS.install",
        "request('sync'": "TIMEOUTS.sync",
        "request('restart/ack'": "TIMEOUTS.restartAck",
        "request('integration/add'": "TIMEOUTS.integrationAdd",
        "request('options/start'": "TIMEOUTS.optionsStart",
        "request('options/poll?flow_id='": "TIMEOUTS.poll",
        "request('options/save'": "TIMEOUTS.save",
        "request('options/cancel'": "TIMEOUTS.cancel",
    }
    for endpoint, ref in endpoint_timeouts.items():
        idx = JS.find(endpoint)
        assert idx >= 0, f"未找到端点调用：{endpoint}"
        window = JS[idx:idx + 500]
        assert re.search(r"timeout:\s*" + re.escape(ref) + r"\b", window), (
            f"{endpoint} 未在 500 字符内绑定 timeout: {ref}"
        )

    # 整个文件里不允许出现 ≥150s 的显式超时字面量（都走 TIMEOUTS 命名常量）
    literals = [int(v) for v in re.findall(r"timeout:\s*(\d+)", JS)]
    assert all(v < NGINX_VIVO_READ_TIMEOUT_MS for v in literals)
    assert "timeout || 30000" in JS
    # 不要写死 150000 以上的毫秒字面量
    assert not [v for v in re.findall(r"\b(\d{6,})\b", JS) if int(v) >= NGINX_VIVO_READ_TIMEOUT_MS]


def test_vivo_nginx_proxy_route_has_150s_read_timeout():
    # 后端同批在 run.sh 与 ingress.conf 各加一份 /api/vivo/ 反代（端口 11002）
    for name, text in (("run.sh", RULE_SH), ("ingress.conf", INGRESS)):
        match = re.search(r"location /api/vivo/ \{([\s\S]*?)\}", text)
        assert match, f"{name} 缺少 location /api/vivo/"
        block = match.group(1)
        assert "proxy_pass http://127.0.0.1:11002/;" in block, name
        assert "proxy_read_timeout 150s;" in block, name
    # 前端最大预算 90s，低于 nginx 150s，留 60s 余量
    assert NGINX_VIVO_READ_TIMEOUT_MS == 150_000
    block = re.search(r"var TIMEOUTS = \{([\s\S]*?)\};", JS).group(1)
    values = [int(v) for v in re.findall(r":\s*(\d+)", block)]
    assert max(values) <= 90_000 < NGINX_VIVO_READ_TIMEOUT_MS


# ---------------------------------------------------------------------------
# 入口导出
# ---------------------------------------------------------------------------


def test_vivo_exports_window_vivo_life_init_and_refresh():
    assert re.search(r"window\.VivoLife\s*=\s*\{\s*init:\s*init,\s*refresh:\s*refresh\s*\};", JS)
    assert "DOMContentLoaded" in JS
    # 初始化即加载 status（不用等用户点页签）
    init_fn = _extract("init", JS)
    assert "refresh();" in init_fn
    # 遮罩/关闭按钮统一走 data-vivo-action="close-modal"，由 onModalClick 汇到 closeModal
    click_fn = _extract("onModalClick", JS)
    assert "if (action === 'close-modal') closeModal();" in click_fn
    assert "onRootClick" in JS
    assert "onRootChange" in JS
    assert "onModalChange" in JS
    assert "onModalInput" in JS
