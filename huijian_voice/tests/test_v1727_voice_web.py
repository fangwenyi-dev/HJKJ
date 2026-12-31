# -*- coding: utf-8 -*-
"""v1.7.27 语音加载项 Web 前端缺陷回归钉。

覆盖：
  - 设置未加载完成禁用保存（#saveBtn/#saveMusicBtn + v2SettingsReady 守卫）
  - 环境变量覆盖项只读展示且从保存体省略（stt.provider / power.unload_when_idle_min）
  - api() 保留后端 error 字段；其余 j.message 处理同类修复
  - Music Assistant：ha_unavailable 保留 flow/轮询、abort 本地关闭、
    表单草稿/重试、cancelSetup 检查 res.ok、语义错误 class
  - TTS：自定义数字音色按字符串提交、重选音色不被异步重扫翻回
  - 模型表：下载后立即刷新 + 单一定时器自动刷新、保存后同步、连接测试超时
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
    return WWW.joinpath(*parts).read_text(encoding="utf-8")


def _html() -> str:
    return _read("index.html")


def _v2() -> str:
    return _read("js", "v2.js")


def _ma() -> str:
    return _read("js", "music-assistant.js")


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
    assert r.returncode == 0, f"node 执行失败：{r.stderr[-1500:]}"
    line = [x for x in r.stdout.splitlines() if x.startswith("<<RESULT>>")]
    assert line, f"node 没产出结果：{r.stdout[-800:]}"
    return json.loads(line[-1][len("<<RESULT>>"):])


def _as_pretty(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2)


# ── 1. 设置就绪前禁用保存 ─────────────────────────────────────────────
def test_save_buttons_start_disabled_until_settings_ready():
    html = _html()
    assert re.search(r'<button[^>]*id="saveBtn"[^>]*\bdisabled\b', html), \
        "#saveBtn 初始未禁用"
    assert re.search(r'<button[^>]*id="saveMusicBtn"[^>]*\bdisabled\b', html), \
        "#saveMusicBtn 初始未禁用"
    assert 'window.v2SettingsReady = function () {' in _v2()

    js = "\n".join([
        '"use strict";',
        "let settingsLoaded = false;",
        "let settingsSnapshot = null;",
        "const buttons = {",
        '  saveBtn: { disabled: true, getAttribute: () => null },',
        '  saveMusicBtn: { disabled: true, getAttribute: () => null }',
        "};",
        "const document = { getElementById: id => buttons[id] || null };",
        _js_function(_v2(), "settingsReady"),
        _js_function(_v2(), "syncSaveButtonsReady"),
        _js_function(_v2(), "rememberSettings"),
        "const out = {};",
        "out.initial = { save: buttons.saveBtn.disabled,",
        "  music: buttons.saveMusicBtn.disabled, ready: settingsReady() };",
        "rememberSettings({ llm: { profiles: [] } });",
        "out.loaded = { save: buttons.saveBtn.disabled,",
        "  music: buttons.saveMusicBtn.disabled, ready: settingsReady() };",
        "settingsLoaded = false; settingsSnapshot = null;",
        "buttons.saveBtn.disabled = true; buttons.saveMusicBtn.disabled = true;",
        "const ignored = rememberSettings(null);",
        "out.ignored = { returned: ignored, save: buttons.saveBtn.disabled,",
        "  ready: settingsReady() };",
        "// 正在保存（aria-busy）的按钮不能被就绪同步提前解锁",
        "settingsLoaded = true; settingsSnapshot = {};",
        "buttons.saveBtn.disabled = true;",
        'buttons.saveBtn.getAttribute = k => k === "aria-busy" ? "true" : null;',
        "buttons.saveMusicBtn.disabled = true;",
        "syncSaveButtonsReady();",
        "out.busy = { save: buttons.saveBtn.disabled, music: buttons.saveMusicBtn.disabled };",
        'console.log("<<RESULT>>" + JSON.stringify(out));',
    ])
    res = _run_node(js)
    assert res["initial"] == {"save": True, "music": True, "ready": False}, _as_pretty(res)
    assert res["loaded"] == {"save": False, "music": False, "ready": True}, _as_pretty(res)
    assert res["ignored"] == {"returned": None, "save": True, "ready": False}, _as_pretty(res)
    assert res["busy"] == {"save": True, "music": False}, _as_pretty(res)


def test_index_save_handler_guards_readiness_and_omits_env_overrides():
    html = _html()
    start = html.index('$("#saveBtn").onclick')
    end = html.index("function safeJson", start)
    handler = html[start:end]
    assert "window.v2SettingsReady" in handler
    assert "_saveBtn.disabled = false;" in handler  # 既有在途闩测试锚点

    js = "\n".join([
        '"use strict";',
        "const posted = [];",
        "const toasts = [];",
        "let loadModelsCalls = 0;",
        "let currentReady = true;",
        "const els = {};",
        "function mkEl(){ return { value:'', checked:false, disabled:false,",
        "  textContent:'', style:{}, dataset:{},",
        "  setAttribute(k,v){ this[k]=v; }, removeAttribute(k){ delete this[k]; } }; }",
        "function $(sel){ return els[sel] || (els[sel] = mkEl()); }",
        "let _envOverrideKeys = [];",
        "let S = { tts: { speed: 1.25 } };",
        'let ttsFmt = "", ttsRate = 0;',
        "function safeJson(){ return {}; }",
        "function ttsSidPatch(){ return {}; }",
        "function _maCollect(){ return {}; }",
        "function llmReady(){ return true; }",
        "function confirm(){ return true; }",
        "function toast(m){ toasts.push(String(m)); }",
        "function post(path, body){ posted.push({ path: path, body: body });",
        "  return Promise.resolve({ settings: {} }); }",
        "function loadModels(){ loadModelsCalls += 1; }",
        "function envOverrideNames(){ return _envOverrideKeys.map(k =>",
        '  k === "stt.provider" ? "STT 引擎" : "空闲卸载分钟"); }',
        "const window = { v2SettingsReady: () => currentReady };",
        '$("#tts_speed").value = "1.25";',
        '$("#stt_provider").value = "cloud";',
        '$("#stt_local_model").value = "firered_aed";',
        '$("#tts_provider").value = "local_kokoro";',
        '$("#unload").value = "15";',
        '$("#music_player").value = "media_player.x";',
        '$("#nlu_enabled").checked = true;',
        '$("#nlu_creation").checked = true;',
        '$("#music_wait").checked = true;',
        handler,
        "(async () => {",
        "  const out = {};",
        "  // 未就绪：即使按钮被强行解除 disabled 也必须拦下",
        '  currentReady = false; $("#saveBtn").disabled = false;',
        '  await $("#saveBtn").onclick();',
        "  out.not_ready = { posts: posted.length, toasts: toasts.slice(),",
        '    disabled: $("#saveBtn").disabled };',
        "  // 就绪 + 两个 env 覆盖键：保存体必须省略对应字段，其他字段保留",
        "  posted.length = 0; toasts.length = 0; currentReady = true;",
        '  _envOverrideKeys = ["stt.provider", "power.unload_when_idle_min"];',
        '  $("#saveBtn").disabled = false;',
        '  await $("#saveBtn").onclick();',
        "  const body = posted[0] ? posted[0].body : null;",
        "  out.ready = { posts: posted.length, body: body, loadModelsCalls: loadModelsCalls,",
        '    toasts: toasts.slice(), disabled: $("#saveBtn").disabled };',
        "  out.has_stt_provider = !!(body && body.stt &&",
        '    Object.prototype.hasOwnProperty.call(body.stt, "provider"));',
        "  out.has_unload = !!(body && body.power &&",
        '    Object.prototype.hasOwnProperty.call(body.power, "unload_when_idle_min"));',
        '  console.log("<<RESULT>>" + JSON.stringify(out));',
        "})();",
    ])
    res = _run_node(js)
    assert res["not_ready"]["posts"] == 0, _as_pretty(res)
    assert res["not_ready"]["disabled"] is True, _as_pretty(res)
    assert any("尚未加载完成" in t for t in res["not_ready"]["toasts"])
    ready = res["ready"]
    assert ready["posts"] == 1, _as_pretty(res)
    assert res["has_stt_provider"] is False, _as_pretty(res)
    assert res["has_unload"] is False, _as_pretty(res)
    assert ready["body"]["stt"]["local_model"] == "firered_aed"
    assert ready["body"]["stt"]["cloud"]["base_url"] == ""
    assert ready["body"]["music"]["player_entity"] == "media_player.x"
    assert ready["loadModelsCalls"] == 1, "保存成功后应刷新模型表（in_use/删除按钮同步）"
    assert ready["disabled"] is False
    assert any("仍由加载项配置覆盖" in t for t in ready["toasts"])


# ── 2. env 覆盖项只读 ─────────────────────────────────────────────────
def test_env_override_controls_disabled_and_hints_preserved():
    html = _html()
    m = re.search(r"const ENV_OVERRIDE_FIELDS = \{.*?\n\};", html, re.S)
    assert m
    js = "\n".join([
        '"use strict";',
        "const els = {};",
        "function $(sel){ if (!els[sel]) els[sel] = { style:{}, textContent:'', disabled:false };",
        "  return els[sel]; }",
        "let S = { stt: { provider: 'cloud' }, power: { unload_when_idle_min: 15 } };",
        "let _envOverrideKeys = [];",
        m.group(0),
        _js_function(html, "envOverrideNames"),
        _js_function(html, "renderEnvOverrideHints"),
        "const out = {};",
        'renderEnvOverrideHints();',
        'out.off = { stt: $("#stt_provider").disabled, unload: $("#unload").disabled,',
        '  sttHint: $("#sttEnvHint").style.display };',
        '_envOverrideKeys = ["stt.provider", "power.unload_when_idle_min"];',
        "renderEnvOverrideHints();",
        "out.on = { stt: $('#stt_provider').disabled, unload: $('#unload').disabled,",
        "  sttHint: $('#sttEnvHint').style.display, unloadHint: $('#unloadEnvHint').style.display,",
        "  sttText: $('#sttEnvHint').textContent, unloadText: $('#unloadEnvHint').textContent,",
        "  names: envOverrideNames() };",
        'console.log("<<RESULT>>" + JSON.stringify(out));',
    ])
    res = _run_node(js)
    assert res["off"] == {"stt": False, "unload": False, "sttHint": "none"}, _as_pretty(res)
    on = res["on"]
    assert on["stt"] is True and on["unload"] is True, _as_pretty(res)
    assert on["sttHint"] == "" and on["unloadHint"] == ""
    assert "该值由加载项配置覆盖" in on["sttText"]
    assert "当前：" in on["sttText"] and "云端" in on["sttText"]
    assert "空闲卸载分钟" in on["unloadText"] and "15" in on["unloadText"]
    assert on["names"] == ["STT 引擎", "空闲卸载分钟"]


# ── 3. api() 错误字段 ─────────────────────────────────────────────────
def test_api_error_prefers_message_then_error_then_http_status():
    html = _html()
    api_fn = _js_function(html, "api")
    assert 'j.message || j.error || ("HTTP "+r.status)' in api_fn
    # 其余手写 j.message 消费点同类修复（TTS 试听 / 自定义音色上传）。
    for marker in (
        'throw new Error(j.message || j.error || ("HTTP " + r.status))',
        'throw new Error(j.message||j.error||("HTTP "+r.status))',
    ):
        assert marker in html, marker

    js = "\n".join([
        '"use strict";',
        "const API_TIMEOUT_MS = 12000;",
        "function U(p){ return p; }",
        "let current = null;",
        "async function fetch(){ return current; }",
        "function mkResp(status, body){ return { ok: status >= 200 && status < 300,",
        "  status: status, headers: { get: () => 'application/json' },",
        "  json: async () => body }; }",
        api_fn,
        "(async () => {",
        "  const out = {};",
        "  current = mkResp(400, { error: '后端原始错误' });",
        "  try { await api('/x'); out.error = 'no-throw'; }",
        "  catch (e) { out.error = e.message; }",
        "  current = mkResp(500, { message: 'message 优先', error: '次选' });",
        "  try { await api('/x'); out.message = 'no-throw'; }",
        "  catch (e) { out.message = e.message; }",
        "  current = mkResp(403, {});",
        "  try { await api('/x'); out.fallback = 'no-throw'; }",
        "  catch (e) { out.fallback = e.message; }",
        '  console.log("<<RESULT>>" + JSON.stringify(out));',
        "})();",
    ])
    res = _run_node(js)
    assert res == {
        "error": "后端原始错误",
        "message": "message 优先",
        "fallback": "HTTP 403",
    }, _as_pretty(res)


# ── 4. TTS 音色 ───────────────────────────────────────────────────────
def test_tts_custom_numeric_voice_is_sent_as_string_and_official_as_int():
    html = _html()
    fn = _js_function(html, "ttsSidPatch")
    assert 'opt.dataset.custom' in fn
    js = "\n".join([
        '"use strict";',
        'let provider = "local_kokoro";',
        "const sel = { value: '', selectedIndex: -1, options: [] };",
        "function $(s){ if (s === '#tts_provider') return { value: provider };",
        "  if (s === '#tts_sid') return sel; return {}; }",
        'const TTS_SID_OWNER = "local_kokoro";',
        fn,
        "function setOptions(values, pick){ sel.options = values.map(v => ({",
        "  value: String(v), dataset: {} })); sel.selectedIndex =",
        "  sel.options.findIndex(o => o.value === String(pick));",
        "  sel.value = sel.selectedIndex >= 0 ? String(pick) : '';",
        "  return sel.options[sel.selectedIndex]; }",
        "const out = {};",
        "setOptions(['12'], '12'); out.official = ttsSidPatch();",
        "let opt = setOptions(['123'], '123'); opt.dataset.custom = '1';",
        "out.custom_digit = ttsSidPatch();",
        "opt = setOptions(['myVoice'], 'myVoice'); opt.dataset.custom = '1';",
        "out.custom_text = ttsSidPatch();",
        'setOptions([], ""); out.empty = ttsSidPatch();',
        'provider = "local_melo"; setOptions([\'0\'], \'0\'); out.other = ttsSidPatch();',
        'console.log("<<RESULT>>" + JSON.stringify(out));',
    ])
    res = _run_node(js)
    assert res["official"] == {"sid": 12}, _as_pretty(res)
    assert res["custom_digit"] == {"sid": "123"}, _as_pretty(res)
    assert res["custom_text"] == {"sid": "myVoice"}, _as_pretty(res)
    assert res["empty"] == {} and res["other"] == {}, _as_pretty(res)


def test_tts_change_listener_and_rescan_do_not_flip_selection_back():
    html = _html()
    assert '$("#tts_sid").addEventListener("change"' in html
    assert "_kokoroSid = this.value" in html

    js = "\n".join([
        '"use strict";',
        "class Option { constructor(text, value){ this.text = String(text);",
        "  this.value = String(value); this.dataset = {}; } }",
        "class Sel { constructor(){ this.options = []; this._val = '';",
        "  this.dataset = {}; }",
        "  add(o){ if (!(o instanceof Option)) o = new Option(o.text, o.value);",
        "    o.remove = () => this.remove(o); this.options.push(o);",
        "    if (!this._val) this._val = String(o.value); }",
        "  remove(o){ const i = this.options.indexOf(o); if (i >= 0) {",
        "    // 真实单选 select 删除当前选中项会自动落到第一个有效项；测试替身必须同形，",
        "    // 否则会把“翻回官方默认”的真回归误判成通过。",
        "    if (String(o.value) === this._val) this._val =",
        "      this.options.length > 1 ? String(this.options[i === 0 ? 1 : 0].value) : '';",
        "    this.options.splice(i, 1); } }",
        "  get value(){ return this._val; }",
        "  set value(v){ const s = String(v); this._val =",
        "    this.options.some(o => o.value === s) ? s : ''; }",
        "  get selectedIndex(){ return this.options.findIndex(o =>",
        "    o.value === this._val); } }",
        "let sel = new Sel(); let tvPanel = { textContent: '' };",
        "function $(s){ if (s === '#tts_sid') return sel;",
        "  if (s === '#tv_panel') return tvPanel; return {}; }",
        'const TTS_SID_OWNER = "local_kokoro";',
        "const KOKORO_DEFAULT_SID = 28;",
        "let _kokoroSid = '28';",
        "let _tvmeta = null;",
        "let pending = null;",
        "function api(){ return new Promise(res => { pending = res; }); }",
        _js_function(html, "refreshVoicesPanel"),
        "(async () => {",
        "  const out = {};",
        "  // 场景一：重扫在途时用户从 28 改选官方 12，返回后不得翻回旧 28",
        "  sel.dataset.eng = TTS_SID_OWNER;",
        "  sel.add(new Option('a', '12')); sel.add(new Option('b', '28'));",
        "  sel.value = '28'; _kokoroSid = '28';",
        "  const p1 = refreshVoicesPanel();",
        "  sel.value = '12'; _kokoroSid = '12';",
        "  pending({ preview: [], official_count: 103, per_voice_bytes: 1,",
        "    injected: {}, dir: '/d' });",
        "  await p1;",
        "  out.picked = { value: sel.value, kokoro: _kokoroSid };",
        "  // 场景二：选中的自定义音色在重扫时先被移除再恢复，仍应选中它",
        "  sel = new Sel(); tvPanel = { textContent: '' };",
        "  sel.dataset.eng = TTS_SID_OWNER;",
        "  sel.add(new Option('a', '12')); sel.add(new Option('b', '28'));",
        "  const custom = new Option('myvoice', 'myvoice');",
        "  custom.dataset.custom = '1'; sel.add(custom);",
        "  sel.value = 'myvoice'; _kokoroSid = 'myvoice';",
        "  const p2 = refreshVoicesPanel();",
        "  pending({ preview: [{ name: 'myvoice', sid: 103, valid: true }],",
        "    official_count: 103, per_voice_bytes: 1, injected: {}, dir: '/d' });",
        "  await p2;",
        "  out.custom = { value: sel.value, kokoro: _kokoroSid };",
        '  console.log("<<RESULT>>" + JSON.stringify(out));',
        "})();",
    ])
    res = _run_node(js)
    assert res["picked"] == {"value": "12", "kokoro": "12"}, _as_pretty(res)
    assert res["custom"] == {"value": "myvoice", "kokoro": "myvoice"}, _as_pretty(res)


def test_save_music_refreshes_player_current_endpoint_marker():
    """保存默认端点后，播放器卡的“当前端点”必须立即跟随，而不是等下一次手动刷新。"""
    src = _ma()
    start = src.index("async function saveMusicSettings(")
    end = src.index("async function setDefaultEndpoint(", start)
    assert "renderPlayers(MA.status)" in src[start:end]


# ── 5. 模型刷新与超时 ────────────────────────────────────────────────
def test_model_download_refresh_single_timer_and_timeout():
    html = _html()
    v2 = _v2()
    for marker in (
        "function scheduleModelAutoRefresh(snap)",
        "function stopModelAutoRefresh()",
        "let _modelAutoTimer = null;",
        'raw === "downloading" || raw === "checking" || raw === "extracting"',
    ):
        assert marker in html, marker
    assert 'toast("已加入下载队列，进度看当前模型表")' in html
    assert "进度看「状态」页" not in html
    assert 'await post("/api/models/download"' in html
    # 下载成功分支立即重新拉模型表
    dl = html[html.index('tb.querySelectorAll("button[data-dl]")'):]
    dl = dl[:dl.index('tb.querySelectorAll("button[data-del]")')]
    assert "await loadModels();" in dl, dl
    # 切引擎保存成功后也会刷新模型表
    save = html[html.index('$("#saveBtn").onclick'):html.index("function safeJson")]
    assert "loadModels()" in save
    # 模型页可见性由 v2 离开时清定时器；进入/切回模型页仍调 loadModels()
    assert "window.stopModelAutoRefresh" in v2
    set_tab = _js_function(v2, "setTopTab")
    assert 'if (name !== "models"' in set_tab
    assert "window.loadModels()" in set_tab or "window.loadModels" in set_tab
    # 连接测试超时必须大于后端 65s
    test_conn = _js_function(v2, "testConnection")
    assert "75000" in test_conn, "LLM 连接测试超时仍小于后端 65s"
    assert "35000" not in test_conn

    js = "\n".join([
        '"use strict";',
        "let _modelAutoTimer = null;",
        "let visible = true;",
        "let loadModelsCalls = 0;",
        "function modelTabVisible(){ return visible; }",
        "const timers = new Map(); let nextId = 1;",
        "function setTimeout(fn, ms){ const id = nextId++;",
        "  timers.set(id, { fn: () => { timers.delete(id); fn(); }, ms });",
        "  return id; }",
        "function clearTimeout(id){ timers.delete(id); }",
        "function loadModels(){ loadModelsCalls += 1; }",
        _js_function(html, "stopModelAutoRefresh"),
        _js_function(html, "scheduleModelAutoRefresh"),
        "const out = {};",
        "const downloading = { asr_x: { state: 'downloading', ready: false } };",
        "scheduleModelAutoRefresh(downloading);",
        "out.first = { count: timers.size, ms: [...timers.values()][0] && [...timers.values()][0].ms };",
        "scheduleModelAutoRefresh(downloading);",
        "out.second = { count: timers.size };",
        "// 定时器触发后应重新 loadModels",
        "const timer = [...timers.values()][0]; timer.fn();",
        "out.fired = { loadModelsCalls: loadModelsCalls, count: timers.size };",
        "// 无进行中状态 / 页面不可见都不挂定时器",
        "scheduleModelAutoRefresh({ a: { state: 'ready', ready: true },",
        "  b: { state: 'pending', ready: false } });",
        "out.idle = { count: timers.size };",
        "visible = false; scheduleModelAutoRefresh(downloading);",
        "out.hidden = { count: timers.size };",
        "visible = true;",
        "for (const s of ['checking', 'extracting']) {",
        "  scheduleModelAutoRefresh({ x: { state: s, ready: false } });",
        "  out[s] = { count: timers.size };",
        "  stopModelAutoRefresh();",
        "}",
        'console.log("<<RESULT>>" + JSON.stringify(out));',
    ])
    res = _run_node(js)
    assert res["first"] == {"count": 1, "ms": 2000}, _as_pretty(res)
    assert res["second"] == {"count": 1}, "重复调用必须替换而不是叠加定时器"
    assert res["fired"] == {"loadModelsCalls": 1, "count": 0}, _as_pretty(res)
    assert res["idle"] == {"count": 0}, _as_pretty(res)
    assert res["hidden"] == {"count": 0}, _as_pretty(res)
    assert res["checking"] == {"count": 1} and res["extracting"] == {"count": 1}, _as_pretty(res)


# ── 6. Music Assistant 错误路径 ──────────────────────────────────────
def test_ma_error_classes_and_abort_close_button():
    js_src = _ma()
    assert "ma-error" in js_src and "ma-warn" in js_src
    assert "#fca5a5" not in js_src and "#e6a23c" not in js_src, \
        "Music Assistant 错误文案仍有内联颜色（应改用 ma-error/ma-warn class）"
    assert "flow.type !== \"abort\"" not in js_src, "abort 仍被排除在按钮渲染之外"

    js = "\n".join([
        '"use strict";',
        "function esc(v){ return String(v == null ? '' : v); }",
        "function badge(){ return ''; }",
        "function link(){ return ''; }",
        "function haUrl(p){ return p; }",
        "function bindSetupButtons(){}",
        "function syncPollNoteDom(){}",
        "function $(id){ return els[id] || (els[id] = { hidden: true, innerHTML: '' }); }",
        "const els = {};",
        "const MA = { flow: null, status: { integration: { installed: false } },",
        "  flowId: 'f1', flowBusy: false, pollNote: '' };",
        _js_function(js_src, "flowButtons"),
        _js_function(js_src, "renderSetup"),
        "MA.flow = { flow_id: 'f1', type: 'abort', reason: 'app_install_failed',",
        "  reason_text: '安装失败' };",
        "renderSetup();",
        "const html = els.maSetupBody.innerHTML;",
        "const out = { html: html, hasCancel: html.indexOf('maSetupCancel') >= 0,",
        "  hasClose: html.indexOf('>关闭<') >= 0, hasError: html.indexOf('ma-error') >= 0 };",
        'console.log("<<RESULT>>" + JSON.stringify(out));',
    ])
    res = _run_node(js)
    assert res["hasCancel"] is True and res["hasClose"] is True, _as_pretty(res)
    assert res["hasError"] is True, _as_pretty(res)
    assert "fca5a5" not in res["html"] and "e6a23c" not in res["html"]


def test_ma_cancel_checks_res_ok_and_restores_polling_only_for_progress():
    js_src = _ma()
    cancel_fn = _js_function(js_src, "cancelSetup")
    assert "res && res.ok" in cancel_fn
    assert "clearFlow();" in cancel_fn

    js = "\n".join([
        '"use strict";',
        "const MA = { flowId: '', flow: null, flowBusy: false, pollTimer: null,",
        "  pollBusy: false, flowEpoch: 0, autoAdvanced: '', cancelBusy: false,",
        "  formDraft: null, pollNote: '' };",
        "const FLOW_KEY = 'huijian.ma.flow';",
        "const POLL_MS = 2000;",
        "const calls = { post: [], toast: [], render: 0, refresh: 0, start: 0, stop: 0 };",
        "let cancelResponse = { ok: false, error: 'ha unavailable' };",
        "let cancelReject = false;",
        "function setupUrl(p){ return p; }",
        "async function post(path, body){ calls.post.push({ path: path, body: body });",
        "  if (cancelReject) throw new Error('网络错误'); return cancelResponse; }",
        "function toast(m){ calls.toast.push(String(m)); }",
        "function renderSetup(){ calls.render += 1; }",
        "function refreshMusicStatus(){ calls.refresh += 1; }",
        "const sessionStorage = { setItem(){}, removeItem(){} };",
        "let intervalSeq = 0;",
        "function setInterval(fn, ms){ calls.start += 1; return ++intervalSeq; }",
        "function clearInterval(id){ calls.stop += 1; }",
        "function pollFlow(){}",
        _js_function(js_src, "saveFlow"),
        _js_function(js_src, "clearFlow"),
        _js_function(js_src, "stopPolling"),
        _js_function(js_src, "startPolling"),
        cancel_fn,
        "(async () => {",
        "  const out = {};",
        "  function reset(){ calls.post.length = 0; calls.toast.length = 0;",
        "    calls.render = 0; calls.start = 0; calls.stop = 0;",
        "    MA.pollTimer = null; MA.cancelBusy = false; intervalSeq = 0; }",
        "  // abort：本地关闭，不发 DELETE/cancel POST",
        "  reset(); MA.flowId = 'a1'; MA.flow = { flow_id: 'a1', type: 'abort' };",
        "  await cancelSetup();",
        "  out.abort = { posts: calls.post.length, flowId: MA.flowId, flow: MA.flow };",
        "  // 进度流程 cancel 返回 ok:false：保留流程并恢复轮询",
        "  reset(); cancelReject = false; cancelResponse = { ok: false, error: 'ha down' };",
        "  MA.flowId = 'p1'; MA.flow = { flow_id: 'p1', type: 'progress', step_id: 'install_app' };",
        "  await cancelSetup();",
        "  out.progress_fail = { posts: calls.post.length, flowId: MA.flowId,",
        "    flowType: MA.flow && MA.flow.type, pollTimer: MA.pollTimer,",
        "    toast: calls.toast.slice() };",
        "  // 表单流程 cancel 失败：保留流程但不恢复轮询",
        "  reset(); MA.flowId = 'f1'; MA.flow = { flow_id: 'f1', type: 'form', step_id: 'manual' };",
        "  await cancelSetup();",
        "  out.form_fail = { posts: calls.post.length, flowId: MA.flowId,",
        "    flowType: MA.flow && MA.flow.type, pollTimer: MA.pollTimer };",
        "  // 网络异常同样保留流程并恢复进度轮询",
        "  reset(); MA.flowId = 'p2'; MA.flow = { flow_id: 'p2', type: 'external_step' };",
        "  cancelReject = true; await cancelSetup();",
        "  out.net_fail = { posts: calls.post.length, flowId: MA.flowId,",
        "    pollTimer: MA.pollTimer, toast: calls.toast.slice() };",
        "  // 成功才 clearFlow",
        "  reset(); cancelReject = false; cancelResponse = { ok: true };",
        "  MA.flowId = 'p3'; MA.flow = { flow_id: 'p3', type: 'progress' };",
        "  await cancelSetup();",
        "  out.success = { posts: calls.post.length, flowId: MA.flowId, flow: MA.flow,",
        "    pollTimer: MA.pollTimer, toast: calls.toast.slice(), refresh: calls.refresh };",
        '  console.log("<<RESULT>>" + JSON.stringify(out));',
        "})();",
    ])
    res = _run_node(js)
    assert res["abort"] == {"posts": 0, "flowId": "", "flow": None}, _as_pretty(res)
    pf = res["progress_fail"]
    assert pf["posts"] == 1 and pf["flowId"] == "p1" and pf["flowType"] == "progress"
    assert pf["pollTimer"] == 1, "取消失败后进度步骤必须恢复轮询"
    assert any("取消 Music Assistant 添加失败" in t and "ha down" in t for t in pf["toast"]), pf
    ff = res["form_fail"]
    assert ff["posts"] == 1 and ff["flowId"] == "f1" and ff["flowType"] == "form"
    assert ff["pollTimer"] is None, "表单步骤取消失败不得恢复轮询"
    nf = res["net_fail"]
    assert nf["flowId"] == "p2" and nf["pollTimer"] == 1
    assert any("网络错误" in t for t in nf["toast"]), nf
    ok = res["success"]
    assert ok["flowId"] == "" and ok["flow"] is None and ok["pollTimer"] is None
    assert ok["toast"] == ["已取消 Music Assistant 添加"]
    assert ok["refresh"] == 1


def test_ma_advance_preserves_form_draft_on_failure_and_does_not_use_stale_draft():
    js_src = _ma()
    adv_fn = _js_function(js_src, "advanceFlow")
    # POST 前不得 renderSetup 重绘表单
    before_post = adv_fn[:adv_fn.index("await post(setupUrl")]
    assert "renderSetup()" not in before_post, "advanceFlow 仍在 POST 前重绘表单"
    assert "MA.formDraft" in js_src
    assert "_captureFormDraft(form);" in js_src
    assert "prevKey !== _draftKey(flow)" in js_src
    assert "flow.reason_text" in js_src

    # _captureFormDraft / _draftFor / _fieldInputHtml 行为 + advanceFlow 失败保留草稿
    script = "\n".join([
        '"use strict";',
        "let MA = { flowId: 'f1', flow: { flow_id: 'f1', type: 'form', step_id: 's1' },",
        "  flowBusy: false, cancelBusy: false, flowEpoch: 0, formDraft: null };",
        "function esc(v){ return String(v == null ? '' : v); }",
        "function _fieldLabel(spec){ return spec.name || ''; }",
        _js_function(js_src, "_draftKey"),
        _js_function(js_src, "_draftFor"),
        _js_function(js_src, "_captureFormDraft"),
        _js_function(js_src, "_fieldDefault"),
        _js_function(js_src, "_fieldOptions"),
        _js_function(js_src, "_fieldKind"),
        _js_function(js_src, "_fieldInputHtml"),
        "const form = { querySelectorAll(){ return [",
        "  { getAttribute(k){ return k === 'data-ma-field' ? 'url' :",
        "    (k === 'data-ma-type' ? 'text' : null); }, value: 'http://127.0.0.1:8095' },",
        "  { getAttribute(k){ return k === 'data-ma-field' ? 'use_app' :",
        "    (k === 'data-ma-type' ? 'boolean' : null); }, checked: true }",
        "]; } };",
        "_captureFormDraft(form);",
        "const out = {};",
        "out.captured = MA.formDraft;",
        "out.same_form = _draftFor({ flow_id: 'f1', type: 'form', step_id: 's1' });",
        "out.new_step = _draftFor({ flow_id: 'f1', type: 'form', step_id: 's2' });",
        "out.other_flow = _draftFor({ flow_id: 'f2', type: 'form', step_id: 's1' });",
        "const html = _fieldInputHtml({ name: 'url', type: 'string' },",
        "  _draftFor({ flow_id: 'f1', type: 'form', step_id: 's1' }));",
        "out.input_html = html;",
        'console.log("<<RESULT>>" + JSON.stringify(out));',
    ])
    res = _run_node(script)
    assert res["captured"]["key"] == "f1|form|s1", _as_pretty(res)
    assert res["captured"]["values"] == {"url": "http://127.0.0.1:8095", "use_app": True}, _as_pretty(res)
    assert res["same_form"] == res["captured"]["values"]
    assert res["new_step"] is None and res["other_flow"] is None, \
        "新 form/step 不得误用旧草稿"
    assert 'value="http://127.0.0.1:8095"' in res["input_html"]

    # advanceFlow 行为：POST 抛错后仍保留草稿且渲染（真实 renderSetup 会用草稿回填）
    js = "\n".join([
        '"use strict";',
        "const MA = { flowId: 'f1', flow: { flow_id: 'f1', type: 'form', step_id: 's1' },",
        "  flowBusy: false, cancelBusy: false, flowEpoch: 0,",
        "  formDraft: { key: 'f1|form|s1', values: { url: 'draft' } } };",
        "const calls = { render: 0, post: 0, handled: 0, toast: [] };",
        "let renderBeforePost = false;",
        "let fail = true;",
        "function setupUrl(p){ return p; }",
        "function renderSetup(){ calls.render += 1; }",
        "function handleFlow(res){ calls.handled += 1; }",
        "function toast(m){ calls.toast.push(String(m)); }",
        "async function post(path, body){",
        "  if (calls.render > 0) renderBeforePost = true;",
        "  calls.post += 1; calls.body = body;",
        "  if (fail) throw new Error('连接失败');",
        "  return { ok: true, flow: { flow_id: 'f1', type: 'form', step_id: 's2' } };",
        "}",
        adv_fn,
        "(async () => {",
        "  await advanceFlow({ url: 'draft' });",
        "  const failed = { render: calls.render, post: calls.post,",
        "    draft: MA.formDraft, renderBeforePost: renderBeforePost,",
        "    toast: calls.toast.slice() };",
        "  calls.render = 0; fail = false;",
        "  await advanceFlow({ url: 'draft2' });",
        "  const succeeded = { render: calls.render, post: calls.post,",
        "    handled: calls.handled, body: calls.body };",
        '  console.log("<<RESULT>>" + JSON.stringify({ failed: failed, succeeded: succeeded }));',
        "})();",
    ])
    res2 = _run_node(js)
    assert res2["failed"]["post"] == 1 and res2["failed"]["render"] == 1, _as_pretty(res2)
    assert res2["failed"]["draft"] == {"key": "f1|form|s1", "values": {"url": "draft"}}
    assert res2["failed"]["renderBeforePost"] is False
    assert any("连接失败" in t for t in res2["failed"]["toast"])
    assert res2["succeeded"]["handled"] == 1 and res2["succeeded"]["body"]["data"] == {"url": "draft2"}


def test_ma_handle_flow_reuses_draft_only_for_same_form_and_passes_ha_unavailable():
    js_src = _ma()
    handle_fn = _js_function(js_src, "handleFlow")
    assert 'res.code === "ha_unavailable"' in handle_fn
    js = "\n".join([
        '"use strict";',
        "const MA = { flowId: 'f1', flow: { flow_id: 'f1', type: 'form', step_id: 's1' },",
        "  formDraft: { key: 'f1|form|s1', values: { url: 'draft' } }, flowStartedAt: 0,",
        "  autoAdvanced: '', pollTimer: null, pollNote: '', pollBusy: false, flowEpoch: 0 };",
        "const calls = { render: 0, note: [], toast: [], start: 0, stop: 0, save: 0,",
        "  clear: 0, refresh: 0, advance: 0, bind: 0 };",
        "function $(id){ return calls.body || (calls.body = { innerHTML: '' }); }",
        "function renderSetup(){ calls.render += 1; }",
        "function setPollNote(m){ calls.note.push(String(m)); MA.pollNote = String(m); }",
        "function startPolling(){ calls.start += 1; MA.pollTimer = 1; }",
        "function stopPolling(){ calls.stop += 1; MA.pollTimer = null; }",
        "function saveFlow(){ calls.save += 1; }",
        "function clearFlow(){ calls.clear += 1; MA.flowId = ''; MA.flow = null; }",
        "function refreshMusicStatus(){ calls.refresh += 1; }",
        "function advanceFlow(){ calls.advance += 1; }",
        "function bindSetupButtons(){ calls.bind += 1; }",
        "function flowButtons(){ return '<div id=\"maSetupCancel\"></div>'; }",
        "function esc(v){ return String(v == null ? '' : v); }",
        "function toast(m){ calls.toast.push(String(m)); }",
        _js_function(js_src, "_draftKey"),
        handle_fn,
        "const out = {};",
        "// 同一 form 带 errors：草稿保留（renderSetup 会用草稿回填）",
        "handleFlow({ ok: true, flow: { flow_id: 'f1', type: 'form', step_id: 's1',",
        "  errors: { url: 'invalid' } } });",
        "out.same = { draft: MA.formDraft, render: calls.render };",
        "// 进入新 step：旧草稿必须清掉",
        "MA.flow = { flow_id: 'f1', type: 'form', step_id: 's1' };",
        "MA.formDraft = { key: 'f1|form|s1', values: { url: 'draft' } };",
        "handleFlow({ ok: true, flow: { flow_id: 'f1', type: 'form', step_id: 's2' } });",
        "out.next = { draft: MA.formDraft, step: MA.flow && MA.flow.step_id };",
        "// ha_unavailable：保留 flow，只给提示并继续轮询，不 toast 刷屏",
        "MA.flowId = 'p1'; MA.flow = { flow_id: 'p1', type: 'progress', step_id: 'install_app' };",
        "MA.pollTimer = null; calls.toast.length = 0; calls.note.length = 0;",
        "handleFlow({ ok: false, code: 'ha_unavailable', error: 'HA 暂时不可用' });",
        "out.transient = { flowId: MA.flowId, flowType: MA.flow && MA.flow.type,",
        "  note: calls.note.slice(), start: calls.start, toast: calls.toast.slice(),",
        "  pollTimer: MA.pollTimer };",
        'console.log("<<RESULT>>" + JSON.stringify(out));',
    ])
    res = _run_node(js)
    assert res["same"]["draft"] == {"key": "f1|form|s1", "values": {"url": "draft"}}, _as_pretty(res)
    assert res["next"]["draft"] is None and res["next"]["step"] == "s2", _as_pretty(res)
    tr = res["transient"]
    assert tr["flowId"] == "p1" and tr["flowType"] == "progress", _as_pretty(res)
    assert "HA 暂时不可用" in tr["note"], _as_pretty(res)
    assert tr["start"] >= 1 and tr["pollTimer"] == 1
    assert tr["toast"] == [], "瞬时不可用不应每轮 toast 刷屏"


def test_ma_poll_keeps_flow_on_ha_unavailable_and_cleans_only_flow_missing():
    js_src = _ma()
    poll_fn = _js_function(js_src, "pollFlow")
    assert 'res.code === "ha_unavailable"' in poll_fn
    assert "clearFlow()" not in poll_fn.split('res.code === "ha_unavailable"')[1].split("return;")[0], \
        "ha_unavailable 分支不得清 flow"

    # ha_unavailable 行为：流程/轮询都保留，只更新非刷屏提示
    js = "\n".join([
        '"use strict";',
        "const MA = { flowId: 'p1', flow: { flow_id: 'p1', type: 'progress' },",
        "  flowBusy: false, pollBusy: false, flowEpoch: 0, flowStartedAt: Date.now(),",
        "  pollTimer: 1, pollNote: '', cancelBusy: false, formDraft: null };",
        "const MAX_POLL_MS = 15 * 60 * 1000;",
        "const calls = { api: 0, note: [], start: 0, stop: 0, toast: [] };",
        "function api(){ calls.api += 1;",
        "  return Promise.resolve({ ok: false, code: 'ha_unavailable', error: 'HA 暂时不可用' }); }",
        "function setupUrl(p){ return p; }",
        "function setPollNote(m){ calls.note.push(String(m)); MA.pollNote = String(m); }",
        "function startPolling(){ calls.start += 1; }",
        "function stopPolling(){ calls.stop += 1; MA.pollTimer = null; }",
        "function toast(m){ calls.toast.push(String(m)); }",
        poll_fn,
        "(async () => {",
        "  await pollFlow();",
        "  const out = { flowId: MA.flowId, flow: MA.flow, note: calls.note,",
        "    start: calls.start, stop: calls.stop, toast: calls.toast,",
        "    pollBusy: MA.pollBusy };",
        '  console.log("<<RESULT>>" + JSON.stringify(out));',
        "})();",
    ])
    res = _run_node(js)
    assert res["flowId"] == "p1" and res["flow"] is not None, _as_pretty(res)
    assert res["note"] == ["HA 暂时不可用"], _as_pretty(res)
    assert res["start"] == 1 and res["stop"] == 0, _as_pretty(res)
    assert res["toast"] == [] and res["pollBusy"] is False, _as_pretty(res)

    # flow_missing 行为：结束清理（清 flow/停轮询/刷新状态）
    js2 = "\n".join([
        '"use strict";',
        "const MA = { flowId: 'p2', flow: { flow_id: 'p2', type: 'progress' },",
        "  flowBusy: false, pollBusy: false, flowEpoch: 0, flowStartedAt: Date.now(),",
        "  pollTimer: 1, pollNote: 'x', cancelBusy: false, formDraft: { key: 'k' },",
        "  autoAdvanced: 'x', status: null };",
        "const MAX_POLL_MS = 15 * 60 * 1000;",
        "const calls = { api: [], stop: 0, save: 0, render: 0, status: 0, players: 0, toast: [] };",
        "function api(path){ calls.api.push(path);",
        "  if (String(path).indexOf('/api/music/status') >= 0)",
        "    return Promise.resolve({ ok: true, integration: { installed: false } });",
        "  return Promise.resolve({ ok: false, code: 'flow_missing', error: '已结束' }); }",
        "function setupUrl(p){ return p; }",
        "function stopPolling(){ calls.stop += 1; MA.pollTimer = null; }",
        "function saveFlow(){ calls.save += 1; }",
        "function renderStatus(){ calls.status += 1; }",
        "function renderSetup(){ calls.render += 1; }",
        "function renderPlayers(){ calls.players += 1; }",
        "function toast(m){ calls.toast.push(String(m)); }",
        "function startPolling(){}",
        poll_fn,
        "(async () => {",
        "  await pollFlow();",
        "  const out = { flowId: MA.flowId, flow: MA.flow, pollTimer: MA.pollTimer,",
        "    formDraft: MA.formDraft, pollNote: MA.pollNote, calls: calls };",
        '  console.log("<<RESULT>>" + JSON.stringify(out));',
        "})();",
    ])
    res2 = _run_node(js2)
    assert res2["flowId"] == "" and res2["flow"] is None, _as_pretty(res2)
    assert res2["pollTimer"] is None and res2["formDraft"] is None and res2["pollNote"] == ""
    assert res2["calls"]["stop"] >= 1 and res2["calls"]["status"] == 1, _as_pretty(res2)
    assert any("添加流程已结束" in t for t in res2["calls"]["toast"])


def test_ma_flow_missing_on_advance_and_cancel_clears_local_flow():
    """v1.7.28：推进/取消收到 flow_missing 必须清死流程并回收状态（不再卡表单）。"""
    js_src = _ma()
    adv_fn = _js_function(js_src, "advanceFlow")
    cancel_fn = _js_function(js_src, "cancelSetup")
    assert 'res.code === "flow_missing"' in adv_fn
    assert 'res.code === "flow_missing"' in cancel_fn
    js = "\n".join([
        '"use strict";',
        "const MA = { flowId: 'f1', flow: { flow_id: 'f1', type: 'form', step_id: 's1' },",
        "  flowBusy: false, cancelBusy: false, flowEpoch: 0, pollTimer: null,",
        "  flowStartedAt: 1, pollBusy: false, formDraft: null, pollNote: '' };",
        "const calls = { toast: [], refresh: 0, post: 0, render: 0, save: 0 };",
        "function setupUrl(p){ return p; }",
        "function toast(m){ calls.toast.push(String(m)); }",
        "function refreshMusicStatus(){ calls.refresh += 1; }",
        "function renderSetup(){ calls.render += 1; }",
        "function saveFlow(){ calls.save += 1; }",
        "function stopPolling(){ MA.pollTimer = null; }",
        "function clearFlow(){ MA.flowId = ''; MA.flow = null; MA.formDraft = null; MA.pollNote = ''; saveFlow(); }",
        "async function post(){ calls.post += 1; return { ok: false, code: 'flow_missing', error: '添加流程已结束或不存在' }; }",
        adv_fn, cancel_fn,
        "(async () => {",
        "  await advanceFlow({});",
        "  const afterAdvance = { flowId: MA.flowId, flow: MA.flow, refresh: calls.refresh,",
        "    toast: calls.toast.slice(), busy: MA.flowBusy };",
        "  MA.flowId = 'f2'; MA.flow = { flow_id: 'f2', type: 'form', step_id: 's1' };",
        "  calls.toast.length = 0; calls.refresh = 0; MA.cancelBusy = false;",
        "  await cancelSetup();",
        "  const afterCancel = { flowId: MA.flowId, flow: MA.flow, refresh: calls.refresh,",
        "    toast: calls.toast.slice(), cancelBusy: MA.cancelBusy };",
        '  console.log("<<RESULT>>" + JSON.stringify({ a: afterAdvance, b: afterCancel }));',
        "})();",
    ])
    res = _run_node(js)
    assert res["a"]["flowId"] == "" and res["a"]["flow"] is None, _as_pretty(res)
    assert res["a"]["refresh"] == 1 and res["a"]["busy"] is False
    assert any("已结束" in t for t in res["a"]["toast"])
    assert res["b"]["flowId"] == "" and res["b"]["flow"] is None, _as_pretty(res)
    assert res["b"]["refresh"] == 1 and res["b"]["cancelBusy"] is False


def test_legacy_merge_restores_user_edits_after_snapshot_apply():
    """v1.7.28：legacy 字段在慢 GET 期间被改，应用快照后按字段恢复编辑值；
    未改字段采用服务端真值（不是整份不加载）。"""
    html = _html()
    funcs = "\n".join(
        _js_function(html, name) for name in (
            "_legacyFormNodes", "_legacyControlState",
            "_captureLegacyFormState", "_collectDirtyLegacyFields",
            "_restoreDirtyLegacyFields"))
    js = "\n".join([
        '"use strict";',
        "let _kokoroSid = 'old';",
        "const speed = { id: 'tts_speed', tagName: 'INPUT', type: 'text',",
        "  value: '1.0', checked: false, disabled: false, isConnected: true };",
        "const llm = { id: 'llm_enabled', tagName: 'INPUT', type: 'checkbox',",
        "  value: 'on', checked: false, disabled: false, isConnected: true };",
        "const untouched = { id: 'tts_rate', tagName: 'INPUT', type: 'text',",
        "  value: '0', checked: false, disabled: false, isConnected: true };",
        "const nodes = [speed, llm, untouched];",
        "const document = { querySelectorAll: function(){ return nodes; } };",
        funcs,
        "const baseline = _captureLegacyFormState();",
        "speed.value = '2.0'; llm.checked = true;",  # user edits during slow GET
        "const dirty = _collectDirtyLegacyFields(baseline);",
        "speed.value = '1.25'; llm.checked = false; untouched.value = '30';",
        "_restoreDirtyLegacyFields(dirty);",
        "const out = { speed: speed.value, llm: llm.checked, untouched: untouched.value,",
        "  dirtyCount: dirty.length };",
        'console.log("<<RESULT>>" + JSON.stringify(out));',
    ])
    res = _run_node(js)
    assert res == {"speed": "2.0", "llm": True, "untouched": "30", "dirtyCount": 2}, _as_pretty(res)


def test_v2_settings_rev_accessors_and_engine_save_feedback():
    js = _v2()
    assert "window.v2SettingsLegacyRev = function () {" in js
    assert "window.v2SettingsManagerRev = function () {" in js
    assert 'bumpSettingsRev("legacy")' in js
    assert "设置尚未加载完成，请稍后再试" in js


def test_music_settings_guard_and_save_button_recovery():
    js_src = _ma()
    for marker in ("function musicSettingsReady()", "window.v2SettingsReady"):
        assert marker in js_src, marker
    collect_fn = _js_function(js_src, "collectMusic")
    save_fn = _js_function(js_src, "saveMusicSettings")
    assert "musicSettingsReady()" in collect_fn
    assert "musicSettingsReady()" in save_fn
    assert "!musicSettingsReady()" in save_fn

    js = "\n".join([
        '"use strict";',
        "const MA = { status: { music: {} } };",
        "let ready = false;",
        "const calls = { post: [], toast: [] };",
        "const btn = { disabled: true };",
        "function $(s){ if (s === 'saveMusicBtn') return btn;",
        "  if (s === 'music_player') return { value: ' media_player.x ' };",
        "  if (s === 'music_wait') return { checked: true };",
        "  if (s === 'saveMusicMsg') return { textContent: '' };",
        "  return {}; }",
        "function _maCollect(){ return { '客厅': 'media_player.x' }; }",
        "function toast(m){ calls.toast.push(String(m)); }",
        "function renderPlayers(){ calls.players = (calls.players || 0) + 1; }",
        "async function post(path, body){ calls.post.push({ path: path, body: body });",
        "  return { ok: true }; }",
        "const window = { v2SettingsReady: () => ready };",
        _js_function(js_src, "musicSettingsReady"),
        collect_fn,
        save_fn,
        "(async () => {",
        "  const out = {};",
        "  out.not_ready = { collect_undefined: collectMusic() === undefined,",
        "    save: await saveMusicSettings(true),",
        "    posts: calls.post.length, disabled: btn.disabled };",
        "  ready = true; btn.disabled = false;",
        "  const saved = await saveMusicSettings(true);",
        "  out.ready = { saved: saved, posts: calls.post.length,",
        "    body: calls.post[0] && calls.post[0].body, disabled: btn.disabled };",
        '  console.log("<<RESULT>>" + JSON.stringify(out));',
        "})();",
    ])
    res = _run_node(js)
    nr = res["not_ready"]
    assert nr["collect_undefined"] is True and nr["save"] is False and nr["posts"] == 0, _as_pretty(res)
    assert nr["disabled"] is True
    rd = res["ready"]
    assert rd["saved"] is True and rd["posts"] == 1 and rd["disabled"] is False, _as_pretty(res)
    assert rd["body"] == {
        "music": {
            "player_entity": "media_player.x",
            "area_entities": {"客厅": "media_player.x"},
            "expect_wait_note": True,
        }
    }
