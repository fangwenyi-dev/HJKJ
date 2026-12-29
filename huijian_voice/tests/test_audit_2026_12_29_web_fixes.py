# -*- coding: utf-8 -*-
"""2026-12-29 语音加载项深审（v1.7.12）Web 管理/网页语音回归钉。

覆盖：M8/M9/M10/M13、L1-L4、优化 1-6，以及用户裁定的“网页语音不做录音
文件/系统录音机回退”：HTTPS 按住说话、松手自动识别并发送；HTTP 明确提示
需要 HTTPS，并引导官方 App 原生 Assist 或键盘输入。

行为测试从真实源码摘出函数在 node 中执行（同 test_audit_2026_12_19_web_r2
的口径），其余用源码断言钉住调用链。
"""
import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
WWW = ROOT / "www"
NODE = shutil.which("node")


def _read(*parts: str) -> str:
    return (WWW.joinpath(*parts)).read_text(encoding="utf-8")


def _html() -> str:
    return _read("index.html")


def _js() -> str:
    return _read("js", "v2.js")


def _assistant_html() -> str:
    return _read("assistant.html")


def _assistant_js() -> str:
    return _read("js", "assistant.js")


def _assistant_css() -> str:
    return _read("css", "assistant.css")


def _js_function(source: str, name: str) -> str:
    """按花括号配对摘出函数整块（跳过字符串/注释，够本仓 IIFE 使用）。"""
    m = re.search(rf"(?:async\s+)?function\s+{re.escape(name)}\s*\([^)]*\)\s*\{{", source)
    assert m, f"找不到 JS 函数 {name}"
    i = m.end() - 1
    depth = 0
    quote = ""
    while i < len(source):
        ch = source[i]
        nxt = source[i + 1] if i + 1 < len(source) else ""
        if quote:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = ""
            i += 1
            continue
        if ch in ("'", '"', "`"):
            quote = ch
            i += 1
            continue
        if ch == "/" and nxt == "/":
            end = source.find("\n", i)
            i = len(source) if end < 0 else end + 1
            continue
        if ch == "/" and nxt == "*":
            end = source.find("*/", i + 2)
            i = len(source) if end < 0 else end + 2
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return source[m.start():i + 1]
        i += 1
    raise AssertionError(f"JS 函数 {name} 括号不闭合")


def _run_node(js: str) -> dict:
    if NODE is None:
        pytest.skip("本机无 node，前端行为跑不起来")
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False,
                                     encoding="utf-8") as f:
        f.write(js)
        path = f.name
    try:
        r = subprocess.run([NODE, path], capture_output=True, text=True,
                           timeout=60, encoding="utf-8")
    finally:
        Path(path).unlink(missing_ok=True)
    assert r.returncode == 0, f"node 执行失败：{r.stderr[-1000:]}"
    line = [x for x in r.stdout.splitlines() if x.startswith("<<RESULT>>")]
    assert line, f"node 没产出结果：{r.stdout[-500:]}"
    return json.loads(line[-1][len("<<RESULT>>"):])


def _call_scenario() -> dict:
    nums = "".join([
        '"use strict";\n',
        _js_function(_assistant_js(), "confirmRetireModeForReply"), "\n",
        _js_function(_assistant_js(), "guardClickFromPointerOrKey"), "\n",
        _js_function(_assistant_js(), "onWindowBlur"), "\n",
        _js_function(_assistant_js(), "onHoldClick"), "\n",
        r"""
let state = { micUnsupported: false, turnBusy: false, sheetOpen: false };
let dom = { holdMic: { disabled: false } };
let voice = { phase: "idle", request: null };
let suppressClickUntil = 0;
const calls = [];
function reset(){ calls.length = 0; }
function startPress(source, meta){ calls.push(["start", source]); return true; }
function releasePress(){ calls.push(["release"]); }
function showMicGuidance(){ calls.push(["guidance"]); }
function cancelVoiceCapture(msg){ calls.push(["cancel", String(msg)]); }
const out = {};
voice.phase = "recording"; voice.request = { source: "pointer" }; reset(); onWindowBlur();
out.blur_pointer = calls.slice();
voice.phase = "starting"; voice.request = { source: "keyboard" }; reset(); onWindowBlur();
out.blur_keyboard = calls.slice();
voice.phase = "recording"; voice.request = { source: "click" }; reset(); onWindowBlur();
out.blur_click_source = calls.slice();
voice.phase = "uploading"; voice.request = null; reset(); onWindowBlur();
out.blur_uploading = calls.slice();
state.micUnsupported = true; voice.phase = "idle"; voice.request = null; suppressClickUntil = 0; reset();
onHoldClick();
out.click_http = calls.slice();
state.micUnsupported = false; voice.phase = "idle"; voice.request = null; suppressClickUntil = 0; reset();
onHoldClick();
out.click_start = calls.slice();
voice.phase = "recording"; voice.request = { source: "click" }; suppressClickUntil = 0; reset();
onHoldClick();
out.click_stop = calls.slice();
voice.phase = "recording"; voice.request = { source: "pointer" }; suppressClickUntil = 0; reset();
onHoldClick();
out.click_pointer_active = calls.slice();
voice.phase = "idle"; voice.request = null; suppressClickUntil = Date.now() + 700; reset();
onHoldClick();
out.click_suppressed = calls.slice();
out.confirm_modes = {
  exec: confirmRetireModeForReply({ source: "confirm_exec" }),
  cancel: confirmRetireModeForReply({ source: "confirm_cancel" }),
  other: confirmRetireModeForReply({ source: "confirm" }),
  none: confirmRetireModeForReply(null)
};
console.log("<<RESULT>>" + JSON.stringify(out));
""",
    ])
    return _run_node(nums)


def _apply_settings_scenario() -> dict:
    nums = "".join([
        '"use strict";\n',
        _js_function(_js(), "clone"), "\n",
        _js_function(_js(), "byId"), "\n",
        _js_function(_js(), "normalizeChain"), "\n",
        _js_function(_js(), "applySettings"), "\n",
        r"""
let manager = { profiles: [], active: "", chain: [], selectedId: "",
  iclEnabled: true, iclExamples: "", editorDirty: false, iclDirty: false, loaded: false };
const renderCalls = [];
function renderProfileList(){ renderCalls.push("profiles"); }
function renderEditor(){ renderCalls.push("editor"); }
function renderIcl(){ renderCalls.push("icl"); }
const server = { llm: { profiles: [{ id: "b", name: "B", backend: "openai_chat",
  base_url: "https://b", model: "mb", api_key: "" }], active: "b", chain: ["b"],
  icl_enabled: true, icl_examples: "server-icl" } };
applySettings(server);
const initial = { calls: renderCalls.slice(), profiles: manager.profiles.map(p => p.id),
  selected: manager.selectedId, loaded: manager.loaded, editorDirty: manager.editorDirty,
  iclDirty: manager.iclDirty, iclExamples: manager.iclExamples };
renderCalls.length = 0;
manager.profiles = [{ id: "local", name: "LOCAL", backend: "openai_chat",
  base_url: "http://local", model: "mlocal", api_key: "k" }];
manager.selectedId = "local"; manager.iclEnabled = false;
manager.iclExamples = "unsaved-icl"; manager.editorDirty = true; manager.iclDirty = true;
applySettings(server, { preserveIcl: true });
const saveProfilesResponse = { calls: renderCalls.slice(), profiles: manager.profiles.map(p => p.id),
  selected: manager.selectedId, editorDirty: manager.editorDirty, iclDirty: manager.iclDirty,
  iclEnabled: manager.iclEnabled, iclExamples: manager.iclExamples };
renderCalls.length = 0;
manager.profiles = [{ id: "local2", name: "LOCAL2", backend: "openai_chat",
  base_url: "http://local2", model: "mlocal2", api_key: "" }];
manager.selectedId = "local2"; manager.editorDirty = true; manager.iclDirty = false;
manager.iclEnabled = false; manager.iclExamples = "saved-icl";
applySettings(server, { preserveProfiles: true });
const saveIclResponse = { calls: renderCalls.slice(), profiles: manager.profiles.map(p => p.id),
  selected: manager.selectedId, editorDirty: manager.editorDirty, iclDirty: manager.iclDirty,
  iclEnabled: manager.iclEnabled, iclExamples: manager.iclExamples };
console.log("<<RESULT>>" + JSON.stringify({ initial, saveProfilesResponse, saveIclResponse }));
""",
    ])
    return _run_node(nums)


def _autosave_scenario() -> dict:
    nums = "".join([
        '"use strict";\n',
        _js_function(_js(), "initLlmAutoSave"), "\n",
        r"""
let manager = { autosavePending: 0, settingsRev: 0 };
function bumpSettingsRev(){ manager.settingsRev += 1; }
let llmAutosaveQueue = Promise.resolve();
const postCalls = [];
function postJson(path, patch){ postCalls.push({ path: path, patch: patch });
  return Promise.resolve({ settings: { llm: { enabled: false } } }); }
const toasts = [];
function toast(message){ toasts.push(String(message)); }
const window = { refreshStatus: function () {} };
function mkInput(id){ return { id: id, checked: false, disabled: false, dataset: {},
  _handlers: {}, addEventListener: function (ev, fn) { this._handlers[ev] = fn; } }; }
const inputs = { llm_enabled: mkInput("llm_enabled") };
function el(id){ return inputs[id] || null; }
const LLM_AUTOSAVE_FIELDS = [["llm_enabled", "enabled", "大模型兜底"]];
initLlmAutoSave();
(async () => {
  const input = inputs.llm_enabled;
  input.checked = true;
  input._handlers.change();
  const during = { pending: manager.autosavePending, rev: manager.settingsRev,
    disabled: input.disabled, checked: input.checked, posts: postCalls.length };
  await new Promise(r => setTimeout(r, 0));
  await new Promise(r => setTimeout(r, 0));
  const after = { pending: manager.autosavePending, checked: input.checked,
    disabled: input.disabled, posts: postCalls, toasts: toasts };
  console.log("<<RESULT>>" + JSON.stringify({ during: during, after: after }));
})();
""",
    ])
    return _run_node(nums)


# ── 网页语音：取消录音文件回退 + HTTPS/原生 Assist 指引 ─────────────────
def test_web_voice_has_no_recorder_file_fallback():
    html = _assistant_html()
    js = _assistant_js()
    css = _assistant_css()
    assert 'id="systemRecorderInput"' not in html
    assert not re.search(r'<input[^>]*type=["\']file["\'][^>]*>', html)
    assert " capture" not in html
    assert "系统录音机" not in html
    assert "系统录音机（备选）" not in js
    for gone in (
        "openRecorderPicker", "onSystemRecorderChange", "decodeAudioFile",
        "handleRecordedFile", "recordedFileErrorMessage", "OfflineAudioContext",
        "decodeAudioData", "TARGET_SAMPLE_RATE", "httpRecorder",
    ):
        assert gone not in js, f"录音文件回退残留：{gone}"
    assert ".recorder-fallback" not in css
    assert ".hold-key.fallback-recorder" not in css
    # HTTP 仍然可用的是“提示 + 替代入口”，而不是偷偷打开文件选择器。
    assert 'id="micHttpsNotice"' in html
    assert "当前不是 HTTPS：网页内无法使用麦克风" in html
    assert "原生 Assist" in html and "键盘" in html
    assert "state.micUnsupported = !canUseDirectMic();" in js
    assert "网页麦克风需要 HTTPS" in js
    assert "window.isSecureContext === false" in js


# ── M10 / L3 / M13 行为 ────────────────────────────────────────────────
def test_blur_cancels_all_sources_and_click_path_toggles_http_guidance():
    res = _call_scenario()
    for key in ("blur_pointer", "blur_keyboard", "blur_click_source"):
        assert res[key] and res[key][0][0] == "cancel", key
    assert res["blur_uploading"] == [], "上传阶段失焦不应再取消（此时不再采集）"
    assert res["click_http"] == [["guidance"]], "HTTP click 必须给出明确指引"
    assert res["click_start"] == [["start", "click"]], "读屏 click 应能开始录音"
    assert res["click_stop"] == [["release"]], "读屏 click 再按应结束并发起识别"
    assert res["click_pointer_active"] == [], "pointer 按住录音不受 click 路径干扰"
    assert res["click_suppressed"] == [], "指针/键盘引发的 click 必须被屏蔽，避免双启动"
    assert res["confirm_modes"] == {
        "exec": "submitted-confirm", "cancel": "submitted-cancel",
        "other": "superseded", "none": "superseded",
    }


def test_window_blur_and_lost_pointer_capture_are_wired():
    js = _assistant_js()
    blur = _js_function(js, "onWindowBlur")
    assert "req.source === 'keyboard'" not in blur
    assert "voice.phase === 'starting' || voice.phase === 'recording'" in blur
    assert "dom.holdMic.addEventListener('lostpointercapture', onHoldLostPointerCapture);" in js
    assert "function onHoldLostPointerCapture(event)" in js
    assert "dom.holdMic.addEventListener('click', onHoldClick);" in js
    click = _js_function(js, "onHoldClick")
    assert "if (state.micUnsupported)" in click and "showMicGuidance();" in click
    assert "startPress('click', {})" in click and "releasePress();" in click


def test_typed_confirm_waits_for_reply_before_retiring_card():
    js = _assistant_js()
    run_turn = _js_function(js, "runTurn")
    # 按钮点击立即收口；键盘/语音/快捷指令等文本轮先保留旧卡。
    assert "const isButtonConfirm = origin === 'confirm';" in run_turn
    assert "const deferredConfirmCards = isButtonConfirm ? [] : activeConfirmCards();" in run_turn
    assert "if (isButtonConfirm) retireActiveConfirms(confirmMode);" in run_turn
    # D-3（v1.7.20）锚点漂移：error 路径不再把 deferred 卡标 'superseded'（那会把
    # 「提交失败」误说成「确认已失效——你发送了新的内容」，与服务端可能仍挂确认环相反）。
    # 改为保留旧卡可操作并恢复本轮前的待确认态；成功路径 M13 收口逻辑不变。
    assert "retireConfirmCards(deferredConfirmCards, 'superseded');" not in run_turn
    assert "const prevPendingConfirm = state.pendingConfirm;" in run_turn
    assert "state.pendingConfirm = (prevPendingConfirm && pendingCard) ? prevPendingConfirm : null;" in run_turn
    assert "retireConfirmCards(deferredConfirmCards, confirmRetireModeForReply(reply));" in run_turn
    # 旧的“任何新发送都把确认卡立即标为失效”的无条件路径已不存在。
    assert not re.search(r"^\s*retireActiveConfirms\(confirmMode\);", run_turn, re.M)


# ── M8：局部保存保留另一区块未保存编辑 ───────────────────────────────
def test_partial_save_preserves_other_dirty_section_behavior():
    res = _apply_settings_scenario()
    assert res["initial"] == {
        "calls": ["profiles", "editor", "icl"], "profiles": ["b"], "selected": "b",
        "loaded": True, "editorDirty": False, "iclDirty": False,
        "iclExamples": "server-icl",
    }
    prof = res["saveProfilesResponse"]
    assert prof["calls"] == ["profiles", "editor"], "保存档案不得重绘 ICL（否则清掉未保存编辑）"
    assert prof["profiles"] == ["b"] and prof["editorDirty"] is False
    assert prof["iclDirty"] is True and prof["iclEnabled"] is False
    assert prof["iclExamples"] == "unsaved-icl"
    icl = res["saveIclResponse"]
    assert icl["calls"] == ["icl"], "保存 ICL 不得重绘档案编辑器（否则清掉未保存编辑）"
    assert icl["profiles"] == ["local2"] and icl["selected"] == "local2"
    assert icl["editorDirty"] is True
    assert icl["iclDirty"] is False and icl["iclEnabled"] is True
    assert icl["iclExamples"] == "server-icl"


def test_dirty_state_is_tracked_and_legacy_save_does_not_refresh_over_edits():
    js = _js()
    assert "editorDirty: false," in js and "iclDirty: false," in js
    assert "var preserveProfiles = !!opts.preserveProfiles && manager.editorDirty;" in js
    assert "var preserveIcl = !!opts.preserveIcl && manager.iclDirty;" in js
    # 输入、协议下拉、ICL 开关与文本都要进入 dirty 状态。
    assert js.count("manager.editorDirty = true;") >= 4
    assert js.count("manager.iclDirty = true;") >= 2
    save_profiles = _js_function(js, "saveProfiles")
    assert "applySettings(data.settings || {}, { preserveIcl: true });" in save_profiles
    bind = _js_function(js, "bindManager")
    assert "commitEditor();   // 档案编辑先落到内存" in bind
    assert "applySettings(data.settings || {}, { preserveProfiles: true });" in bind
    wrapper = _js_function(js, "wrapLegacySave")
    assert "!manager.editorDirty && !manager.iclDirty" in wrapper, \
        "旧“保存设置”不得在管理页有未保存编辑时重载覆盖"


# ── M9：自动保存竞态与旧 GET 快照 ──────────────────────────────────────
def test_llm_autosave_guards_reload_and_syncs_checkbox_from_response():
    res = _autosave_scenario()
    during = res["during"]
    assert during["pending"] == 1, "自动保存在途必须置闩"
    assert during["rev"] == 1, "自动保存开始必须递增设置版本"
    assert during["disabled"] is True and during["posts"] == 0
    after = res["after"]
    assert after["pending"] == 0 and after["disabled"] is False
    assert after["posts"] == [{"path": "/api/settings", "patch": {"llm": {"enabled": True}}}]
    assert after["checked"] is False, "成功响应后复选框必须回写服务端值"
    assert any("已自动保存" in t for t in after["toasts"])

    js = _js()
    html = _html()
    assert "window.v2SettingsBusy = function () {" in js
    assert "return manager.autosavePending > 0 || manager.busy;" in js
    refresh = _js_function(js, "refreshManager")
    assert "if (manager.autosavePending > 0) {" in refresh
    assert 'toast("大模型开关正在保存，请稍后再刷新");' in refresh
    assert "if (manager.autosavePending > 0 || manager.settingsRev !== rev0) return;" in refresh
    assert "input.checked = !!saved[key];" in js
    load_settings = _js_function(html, "loadSettings")
    assert load_settings.count("window.v2SettingsBusy") >= 2, \
        "loadSettings 必须在请求前后检查自动保存在途状态，丢弃旧 GET 快照"


def test_settings_tabs_only_load_once_and_backend_reuses_single_get():
    js = _js()
    assert "var settingsLoaded = false;" in js
    assert "var alreadyActive = currentTab === name;" in js
    assert "if (alreadyActive) return;" in js
    assert "function loadSettingsOnce()" in js
    assert "function ensureBackendLoaded()" in js
    backend = js[js.index('} else if (name === "backend") {'):js.index('} else if (name === "scenes") {')]
    assert "ensureBackendLoaded();" in backend
    assert "refreshManager();" not in backend, "进入后端页不得再单独 fetch 一次 /api/settings"
    assert "refreshManager(settings);" in js
    models = js[js.index('} else if (name === "models") {'):js.index('} else if (name === "backend") {')]
    assert "loadSettingsOnce()" in models and "loadModels()" in models
    assert "loadSettingsOnce()" in js[js.index("function ensureBackendLoaded()"):]
    devices = js[js.index('} else if (name === "devices") {'):js.index('} else if (name === "voice") {')]
    assert "loadSettingsOnce()" in devices and "window.loadSettings()" not in devices
    assert "var rev0 = manager.settingsRev;" in js
    # loadSettings 必须把同一份快照返回给 ensureBackendLoaded 复用，否则仍会二次 GET。
    load_settings = _js_function(_html(), "loadSettings")
    assert "S = _settings;" in load_settings
    assert "return S;" in load_settings


# ── L1：旧隐藏导航处理器只绑 .hj-nav 并判空 ───────────────────────────
def test_legacy_nav_handler_is_scoped_and_null_guarded():
    html = _html()
    assert 'document.querySelectorAll("nav button")' not in html
    assert 'document.querySelectorAll(".hj-nav button[data-tab]")' in html
    block = html[html.index('document.querySelectorAll(".hj-nav button[data-tab]")'):]
    block = block[:block.index("/* ── 状态 ── */")]
    assert 'const target = document.getElementById("tab-" + b.dataset.tab);' in block
    assert "if (!target) return;" in block
    assert block.index("if (!target) return;") < block.index('querySelectorAll("main section")')


# ── L2：手机隐藏 .ver-detail 后仍要能看到版本不一致/核心未就绪 ─────────
def test_mobile_version_alert_surfaces_mismatch_and_core_not_ready():
    html = _html()
    css = _read("css", "v2.css")
    assert 'id="versionAlert"' in html and 'role="alert"' in html
    i = html.index("async function refreshStatus")
    blk = html[i:html.index("setInterval(refreshStatus", i)]
    assert blk.count('$("#versionAlert")') >= 2, "成功与 catch 两条路径都要更新告警"
    assert "前端/核心版本不一致" in blk
    assert "核心未就绪" in blk
    assert ".version-alert" in css
    # 紧凑头仍隐藏 .ver-detail，但告警在状态卡内独立显示。
    assert ".ver-detail { display: none; }" in css
    assert ".version-alert {" in css


# ── L4：测试结果绑定档案，切档 abort 并清空 ───────────────────────────
def test_profile_test_result_is_scoped_to_profile():
    js = _js()
    assert "testTicket: 0," in js and "testActive: false," in js and "testController: null" in js
    assert "function cancelProfileTest()" in js
    test_fn = _js_function(js, "testConnection")
    assert "manager.testTicket = (manager.testTicket || 0) + 1;" in test_fn
    assert "if (manager.testTicket !== ticket || manager.selectedId !== p.id) return;" in test_fn
    assert "manager.testController = controller;" in test_fn
    cancel = _js_function(js, "cancelProfileTest")
    assert "controller.abort();" in cancel and "clearTestLine();" in cancel
    assert js.count("if (p.id !== manager.selectedId) cancelProfileTest();") >= 2
    # 切档点击处理里，cancel 必须发生在 commitEditor / 选档之前。
    chain_click = js[js.index("node.addEventListener(\"click\""):]
    chain_click = chain_click[:chain_click.index("commitEditor();")]
    assert "cancelProfileTest" in chain_click


# ── 优化 1/3/5/6：超时、在途禁点、toast 读屏、隐藏页不轮询 ────────────
def test_management_request_timeout_latch_toast_and_hidden_polling():
    html = _html()
    assert "const API_TIMEOUT_MS = 12000;" in html
    assert "new AbortController()" in html
    assert "Promise.race([fetch(U(path), options), timeout])" in html
    assert "reject(new Error(\"请求超时（\"" in html
    assert "clearTimeout(timer);" in html
    # 同步下载/模型重载可以慢，但不能被默认 12s 误杀。
    assert 'post("/api/firmware/download",{version:b.dataset.dl},{timeoutMs:180000})' in html
    assert 'post("/api/system/reload_models", {}, {timeoutMs: 60000})' in html
    i = html.index("async function refreshStatus")
    blk = html[i:html.index("setInterval(refreshStatus", i)]
    assert "if (_stBusy) return;" in blk
    assert blk.index('document.visibilityState === "hidden"') < blk.index("if (_stBusy) return;")
    assert '<div id="toast" role="status" aria-live="polite" aria-atomic="true"></div>' in html
    assert "clearTimeout(t._hideTimer);" in html
    assert "clearTimeout(el._hideTimer);" in _js()
    assert "toast._timer" not in _js()


def test_inflight_guards_for_save_upload_and_ota():
    html = _html()
    save = html[html.index('$("#saveBtn").onclick'):]
    save = save[:save.index("function safeJson")]
    assert "_saveBtn.disabled = true;" in save and "aria-busy" in save
    assert "finally" in save and "_saveBtn.disabled = false;" in save
    upload = html[html.index('$("#tv_upload").onclick'):]
    upload = upload[:upload.index('$("#tv_scan").onclick')]
    assert "_uploadBtn.disabled = true;" in upload and "finally" in upload
    assert "let _otaBusy = false;" in html
    assert html.count("if (_otaBusy) { toast(\"上一次 OTA 操作仍在进行，请稍候\"); return; }") >= 2
    assert "b.disabled = true; b.setAttribute(\"aria-busy\", \"true\");" in html
    assert "_otaBusy = true;" in html and "_otaBusy = false;" in html


def test_backend_options_retry_and_tts_loading_clear_cancel():
    js = _js()
    fn = _js_function(js, "loadBackendOptions")
    assert "manager.optionsLoaded = true;" in fn
    # 只在成功分支置位；失败分支必须复位以便下次刷新重试。
    assert fn.index("manager.optionsLoaded = true;") < fn.index("} catch (e) {")
    assert "manager.optionsLoaded = false;" in fn[fn.index("} catch (e) {"):]
    assert "manager.optionsLoading = true;" in fn and "manager.optionsLoading = false;" in fn
    assistant = _assistant_js()
    assert "合成中 · 点此取消" in assistant
    assert "准备播报 · 点此取消" in assistant
    assert "正在合成语音，点按取消" in assistant
    assert "正在准备语音，点按取消" in assistant


def test_management_voice_copy_no_longer_advertises_recorder():
    html = _html()
    assert "手机系统录音机" not in html
    assert "自动改走系统录音机" not in html
    assert "HTTPS 下按住说话" in html
    assert "备选 · HTTPS 麦克风" in html
