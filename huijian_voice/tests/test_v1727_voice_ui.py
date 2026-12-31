# -*- coding: utf-8 -*-
"""v1.7.27 语音加载项 CSS/UI 与轮询/录音小缺陷回归。

钉四件事：
1. 手机端（≤760px 媒体块）模型表 td3 不再跨满两列与 td4 重叠；名称/状态在第 1 行，
   进度/详情与按钮分列第 2 行，进度可换行、按钮可点；
2. 音乐页错误/警告文案走主题变量：深色保持原内联色观感（#fca5a5 / #e6a23c），
   浅色卡片最深处 #e2f1fc 上 error/warn 对比度均 ≥4.5:1；
3. starsea.js 概览轮询：fetchJson 带 AbortController 12s 超时，两条请求各自在飞
   去重，仅当 body[data-v2-top-tab] === "overview" 时轮询，点「概览」页签立即刷新；
   保留 15s/20s 定时器与 visibilitychange 刷新；
4. assistant.js beginCapture 在创建音频节点前先赋 req.stream，节点创建抛错时
   catch 的 stopTracks 能释放已取得的麦克风；正常录音路径不变。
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


def _starsea_css() -> str:
    return _read("css", "starsea.css")


def _starsea_js() -> str:
    return _read("js", "starsea.js")


def _assistant_js() -> str:
    return _read("js", "assistant.js")


# ── CSS 解析小工具 ──────────────────────────────────────────────────────────
def _strip_comments(css: str) -> str:
    return re.sub(r"/\*.*?\*/", "", css, flags=re.S)


def _block_after(text: str, selector_pattern: str) -> str:
    """取 selector_pattern 后紧跟 `{...}` 的块内容（花括号配对）。"""
    m = re.search(selector_pattern + r"\s*\{", text, re.S)
    assert m, f"CSS 找不到块：{selector_pattern}"
    i = m.end() - 1
    depth = 0
    while i < len(text):
        ch = text[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[m.end():i]
        i += 1
    raise AssertionError(f"CSS 块未闭合：{selector_pattern}")


def _theme_block(css: str, theme: str) -> str:
    return _block_after(css, r'html\[data-theme="%s"\]' % theme)


def _css_var(block: str, name: str) -> str:
    m = re.search(rf"--{re.escape(name)}\s*:\s*([^;]+);", block)
    assert m, f"缺少 CSS 变量 --{name}"
    return m.group(1).strip()


def _rule_decl(block: str, selector: str) -> str:
    m = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", block)
    assert m, f"找不到规则 {selector}"
    return m.group(1)


def _grid_cols(spec: str, total: int = 2) -> set[int]:
    spec = spec.strip()
    if "/" in spec:
        a, b = [x.strip() for x in spec.split("/", 1)]
        start = int(a)
        end = total + 1 if b == "-1" else int(b)
        return set(range(start, end))
    return {int(spec)}


def _grid_row(decl: str) -> int:
    m = re.search(r"grid-row\s*:\s*([^;]+);", decl)
    assert m, f"规则缺少 grid-row：{decl.strip()}"
    return int(m.group(1).strip())


def _grid_col(decl: str) -> str:
    m = re.search(r"grid-column\s*:\s*([^;]+);", decl)
    assert m, f"规则缺少 grid-column：{decl.strip()}"
    return m.group(1).strip()


def _channel(c: int) -> float:
    c = c / 255.0
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def _luminance(hex_color: str) -> float:
    h = hex_color.lstrip("#")
    r, g, b = (int(h[i:i + 2], 16) for i in (0, 2, 4))
    return 0.2126 * _channel(r) + 0.7152 * _channel(g) + 0.0722 * _channel(b)


def _contrast(fg: str, bg: str) -> float:
    a, b = _luminance(fg), _luminance(bg)
    hi, lo = max(a, b), min(a, b)
    return (hi + 0.05) / (lo + 0.05)


# ── 1. 手机端模型表不重叠 ──────────────────────────────────────────────────
def test_mobile_model_table_cells_do_not_overlap():
    css = _strip_comments(_starsea_css())
    # 实际手机端媒体块是 ≤760px（模型表改写位于此块内）。
    mobile = _block_after(css, r"@media\s*\(max-width:\s*760px\)")
    assert "#modelTable" in mobile, "模型表手机端规则不在 ≤760px 媒体块内"

    decls = {
        n: _rule_decl(mobile, f"#modelTable td:nth-child({n})")
        for n in (1, 2, 3, 4)
    }
    rows = {n: _grid_row(decls[n]) for n in (1, 2, 3, 4)}
    cols = {n: _grid_cols(_grid_col(decls[n])) for n in (1, 2, 3, 4)}

    # 名称/状态在第 1 行、各占一列；进度/按钮在第 2 行、各占一列。
    assert rows[1] == 1 and rows[2] == 1
    assert rows[3] == 2 and rows[4] == 2
    assert cols[1] == {1} and cols[2] == {2}
    assert cols[3] == {1}, f"td3 应仅占第 1 列（原 1 / -1 会压住 td4）：{cols[3]}"
    assert cols[4] == {2}, f"td4 应仅占第 2 列：{cols[4]}"
    # 同一行内任意两格列集合不得相交。
    for row in (1, 2):
        cells = [n for n in (1, 2, 3, 4) if rows[n] == row]
        for i, a in enumerate(cells):
            for b in cells[i + 1:]:
                assert not (cols[a] & cols[b]), f"第 {row} 行 td{a}/td{b} 列重叠"
    # 进度/详情可换行、按钮靠右可点。
    assert "min-width: 0" in _rule_decl(mobile, "#modelTable td")
    assert "justify-self: end" in decls[4]
    v2_css = _read("css", "v2.css")
    assert "#modelTable" in v2_css
    assert "overflow-wrap: anywhere" in v2_css
    assert "word-break: break-word" in v2_css


# ── 2. ma-error / ma-warn 主题变量与对比度 ─────────────────────────────────
def test_ma_error_warn_classes_use_theme_variables():
    css = _strip_comments(_starsea_css())
    assert re.search(r"\.ma-error\s*\{\s*color\s*:\s*var\(--sea-ma-error\)\s*;\s*\}", css), \
        ".ma-error 必须使用 --sea-ma-error"
    assert re.search(r"\.ma-warn\s*\{\s*color\s*:\s*var\(--sea-ma-warn\)\s*;\s*\}", css), \
        ".ma-warn 必须使用 --sea-ma-warn"


def test_dark_ma_colors_keep_current_inline_appearance():
    dark = _theme_block(_strip_comments(_starsea_css()), "dark")
    # 深色沿用改动前 music-assistant.js 的内联色，观感不变。
    assert _css_var(dark, "sea-ma-error").lower() == "#fca5a5"
    assert _css_var(dark, "sea-ma-warn").lower() == "#e6a23c"


@pytest.mark.parametrize("bg", ["#f5fafe", "#e2f1fc", "#eef6fc"])
def test_light_ma_colors_pass_wcag_aa_on_light_cards(bg):
    light = _theme_block(_strip_comments(_starsea_css()), "light")
    for name in ("sea-ma-error", "sea-ma-warn"):
        fg = _css_var(light, name)
        assert re.fullmatch(r"#[0-9a-fA-F]{6}", fg), f"--{name} 应为六位十六进制色值：{fg}"
        ratio = _contrast(fg, bg)
        assert ratio >= 4.5, f"--{name}={fg} 在 {bg} 上对比度仅 {ratio:.2f}:1（需 ≥4.5:1）"


def test_light_ma_warn_does_not_reuse_amber_that_fails_on_card():
    """记录选值依据：--sea-amber 在卡片实底 #f5fafe 上不足 4.5:1，故 ma-warn 用更深琥珀。"""
    assert _contrast("#a5671c", "#f5fafe") < 4.5
    light = _theme_block(_strip_comments(_starsea_css()), "light")
    assert _contrast(_css_var(light, "sea-ma-warn"), "#f5fafe") >= 4.5


# ── 3. starsea.js 概览轮询静态契约 ─────────────────────────────────────────
def test_starsea_polling_is_overview_gated_and_timeout_guarded():
    js = _starsea_js()
    # fetchJson：AbortController + 12s 超时（超时真正 abort，busy 不会永久卡死）。
    assert "new AbortController()" in js
    assert "options.signal = controller.signal" in js
    assert "controller.abort()" in js
    assert "Promise.race([request, timeout])" in js
    assert "FETCH_TIMEOUT_MS = 12000" in js
    assert "window.clearTimeout(timer)" in js
    # 两条请求各自在飞去重。
    assert "pollBusy.runtime" in js and "pollBusy.music" in js
    # 仅概览页签可见时轮询。
    assert 'document.body.getAttribute("data-v2-top-tab") === "overview"' in js
    # 两条请求的刷新都带门禁（在飞闩 + 概览页签）。
    for fn, path in (("refreshRuntime", "status.json"), ("refreshMusicSummary", "api/music/status")):
        m = re.search(rf"function {fn}\(\)\s*\{{", js)
        assert m, fn
        at = js.index(path, m.end())
        body = js[m.end():at]
        assert "document.visibilityState === \"hidden\"" in body, fn
        assert "overviewTabActive()" in body, fn
        assert "pollBusy." in body, fn
    # 轮询节奏保留；visibilitychange 可见时仍立即刷新。
    assert "window.setInterval(refreshRuntime, 15000);" in js
    assert "window.setInterval(refreshMusicSummary, 20000);" in js
    assert 'document.addEventListener("visibilitychange", function () {' in js
    # 点「概览」页签立即刷新一次（注册在 .top-tab[data-v2-tab] 上）。
    assert 'document.querySelectorAll(".top-tab[data-v2-tab]")' in js
    assert 'tab.getAttribute("data-v2-tab") !== "overview"' in js
    assert "window.setTimeout(refreshOverviewNow, 0);" in js
    assert "function refreshOverviewNow()" in js


def test_starsea_version_alert_auto_expand_is_untouched():
    js = _starsea_js()
    assert "new MutationObserver(function () {" in js
    assert "if (!alertEl.hidden) setOpen(true);" in js
    assert "window.HuijianVoiceOverview" in js


def _run_node(js: str, *args: str) -> dict:
    if NODE is None:
        pytest.skip("本机无 node，前端行为跑不起来")
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False,
                                     encoding="utf-8") as f:
        f.write(js)
        path = f.name
    try:
        r = subprocess.run([NODE, path, *args], capture_output=True, text=True,
                           timeout=60, encoding="utf-8")
    finally:
        Path(path).unlink(missing_ok=True)
    assert r.returncode == 0, f"node 执行失败：{r.stderr[-1500:]}"
    line = [x for x in r.stdout.splitlines() if x.startswith("<<RESULT>>")]
    assert line, f"node 没产出结果：{r.stdout[-800:]}"
    return json.loads(line[-1][len("<<RESULT>>"):])


_STARSEA_HARNESS = r'''
const fs = require("fs");
const vm = require("vm");
const src = fs.readFileSync(process.argv[2], "utf8");

let seq = 0;
const timers = [];
function fakeSetTimeout(fn, ms) {
  const t = { id: ++seq, fn: fn, ms: Number(ms) || 0, kind: "timeout", cleared: false };
  timers.push(t);
  return t.id;
}
function fakeSetInterval(fn, ms) {
  const t = { id: ++seq, fn: fn, ms: Number(ms) || 0, kind: "interval", cleared: false };
  timers.push(t);
  return t.id;
}
function fakeClear(id) {
  const t = timers.find(function (x) { return x.id === id; });
  if (t) t.cleared = true;
}

const calls = [];
let pending = [];
function fakeFetch(url, options) {
  calls.push({ url: url, options: options || {} });
  return new Promise(function (resolve, reject) {
    pending.push({ url: url, resolve: resolve, reject: reject });
  });
}

const docListeners = {};
const body = {
  attrs: { "data-v2-top-tab": "music" },
  getAttribute: function (k) {
    return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null;
  },
  setAttribute: function (k, v) { this.attrs[k] = v; },
  classList: { toggle: function () {}, add: function () {}, remove: function () {} }
};
function mkTab(name) {
  return {
    _listeners: {},
    getAttribute: function (k) { return k === "data-v2-tab" ? name : null; },
    addEventListener: function (type, fn) {
      (this._listeners[type] = this._listeners[type] || []).push(fn);
    },
    click: function () {
      (this._listeners.click || []).forEach(function (fn) { fn({}); });
    }
  };
}
const overviewTab = mkTab("overview");
const musicTab = mkTab("music");
const document = {
  readyState: "complete",
  visibilityState: "visible",
  body: body,
  documentElement: {
    getAttribute: function () { return "dark"; },
    setAttribute: function () {}
  },
  getElementById: function () { return null; },
  querySelector: function () { return null; },
  querySelectorAll: function (sel) {
    return sel === ".top-tab[data-v2-tab]" ? [overviewTab, musicTab] : [];
  },
  addEventListener: function (type, fn) {
    (docListeners[type] = docListeners[type] || []).push(fn);
  }
};
const window = {
  location: { pathname: "/local/huijian_voice/" },
  localStorage: { setItem: function () {}, getItem: function () { return null; } },
  setTimeout: fakeSetTimeout,
  clearTimeout: fakeClear,
  setInterval: fakeSetInterval,
  clearInterval: fakeClear,
  addEventListener: function () {}
};

vm.runInNewContext(src, {
  window: window,
  document: document,
  fetch: fakeFetch,
  AbortController: AbortController
}, { filename: "starsea.js" });

const tick = function () { return new Promise(function (r) { setTimeout(r, 0); }); };
function fire(t) {
  if (t.cleared) return;
  if (t.kind === "timeout") t.cleared = true;
  t.fn();
}
function runIntervals(ms) {
  timers.filter(function (t) { return t.kind === "interval" && t.ms === ms; }).forEach(fire);
}
function runTimeoutsUpTo(ms) {
  timers.filter(function (t) { return t.kind === "timeout" && t.ms <= ms; }).forEach(fire);
}
function runTimeouts(ms) {
  timers.filter(function (t) { return t.kind === "timeout" && t.ms === ms; }).forEach(fire);
}
const okStatus = {
  ok: true, status: 200,
  json: function () {
    return Promise.resolve({
      version: "1.7.28", uptime_s: 120, sessions: 1,
      stt_loaded: true, tts_loaded: true, stt_kind: "sensevoice"
    });
  }
};
const okMusic = {
  ok: true, status: 200,
  json: function () {
    return Promise.resolve({
      ok: true, integration: { loaded: true },
      server: { reachable: true, version: "2.0" }, players: []
    });
  }
};

(async function () {
  const out = {};
  out.initial_requests = calls.length;
  runIntervals(15000);
  runIntervals(20000);
  musicTab.click();
  runTimeoutsUpTo(0);
  out.other_tab_requests = calls.length;

  body.setAttribute("data-v2-top-tab", "overview");
  overviewTab.click();
  runTimeoutsUpTo(0);
  out.after_overview_click = calls.length;
  out.clicked_paths = calls.map(function (c) {
    return c.url.split("/").slice(-2).join("/");
  });
  out.signals = calls.map(function (c) { return !!(c.options && c.options.signal); });

  runIntervals(15000);
  runIntervals(20000);
  overviewTab.click();
  runTimeoutsUpTo(0);
  out.while_pending = calls.length;

  pending[0].resolve(okStatus);
  pending[1].resolve(okMusic);
  await tick();
  pending = [];

  runIntervals(15000);
  runIntervals(20000);
  out.after_resolve = calls.length;
  pending[0].resolve(okStatus);
  pending[1].resolve(okMusic);
  await tick();
  pending = [];

  runIntervals(20000);
  out.before_timeout = calls.length;
  const stuck = calls[calls.length - 1];
  const sig = stuck.options.signal;
  out.signal_before_timeout = sig ? sig.aborted : null;
  runTimeouts(12000);
  out.signal_after_timeout = sig ? sig.aborted : null;
  await tick();
  runIntervals(20000);
  out.after_timeout_retry = calls.length;
  pending[pending.length - 1].resolve(okMusic);
  await tick();
  pending = [];

  const beforeHidden = calls.length;
  document.visibilityState = "hidden";
  runIntervals(15000);
  runIntervals(20000);
  overviewTab.click();
  runTimeoutsUpTo(0);
  out.hidden_requests = calls.length - beforeHidden;
  document.visibilityState = "visible";
  (docListeners.visibilitychange || []).forEach(function (fn) { fn(); });
  out.visible_refresh = calls.length - beforeHidden;

  console.log("<<RESULT>>" + JSON.stringify(out));
})();
'''


def _starsea_scenario() -> dict:
    return _run_node(_STARSEA_HARNESS, str(WWW / "js" / "starsea.js"))


def test_starsea_behaviour_polls_only_on_overview_tab():
    res = _starsea_scenario()
    assert res["initial_requests"] == 0, "非概览页签初始化时不得请求状态/Music 状态"
    assert res["other_tab_requests"] == 0, "非概览页签的定时器/点击不得触发概览请求"


def test_starsea_behaviour_overview_click_refreshes_immediately():
    res = _starsea_scenario()
    assert res["after_overview_click"] == 2, f"切回概览应立即各刷新一次：{res}"
    # 取 URL 末两段：ingress 前缀 /local/huijian_voice/ 之后分别是 status.json 与 api/music/status。
    assert res["clicked_paths"] == [
        "huijian_voice/status.json", "music/status",
    ], res["clicked_paths"]
    assert res["signals"] == [True, True], "两条请求都应带 AbortSignal"


def test_starsea_behaviour_in_flight_dedupe_and_timeout_release():
    res = _starsea_scenario()
    assert res["while_pending"] == 2, f"在飞期间不得叠加请求：{res}"
    assert res["after_resolve"] == 4, f"响应完成后定时器应恢复各一次请求：{res}"
    assert res["signal_before_timeout"] is False
    assert res["signal_after_timeout"] is True, "12s 超时必须 abort 在飞请求"
    assert res["after_timeout_retry"] == res["before_timeout"] + 1, \
        f"超时后 busy 必须释放，下一轮可重试：{res}"
    assert res["hidden_requests"] == 0, "页面隐藏时不得轮询"
    assert res["visible_refresh"] == 2, "回到前台且停在概览时应立即各刷新一次"


# ── 4. assistant.js 录音流提前挂到 req，异常路径释放 ───────────────────────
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


def test_begin_capture_assigns_stream_before_creating_audio_nodes():
    js = _assistant_js()
    body = _js_function(js, "beginCapture")
    assign = body.index("req.stream = stream;")
    for call in ("ctx.createMediaStreamSource(stream)",
                 "ctx.createScriptProcessor(4096, 1, 1)",
                 "ctx.createGain()"):
        assert call in body, call
        assert assign < body.index(call), f"req.stream 赋值必须早于 {call}"
    assert body.count("req.stream = stream;") == 1, "不得保留创建节点后的旧赋值"
    # catch 路径仍带 stopTracks:true，才能释放 req.stream。
    catch = body[body.index("} catch (error) {"):]
    assert "cleanupVoiceRequest(req, { closeContext: true, stopTracks: true });" in catch


_BEGIN_CAPTURE_HARNESS = r'''
let noop = function () {};
const MAX_RECORD_MS = 15000;
const voice = { request: null, phase: "idle" };
let feedback = [];
function updateVoiceUI() {}
function syncControls() {}
function showMicUnavailable(msg) { feedback.push(msg); }
function handleStreamEnded() {}
const window = { setTimeout: function () { return 1; }, clearTimeout: function () {} };
function node() { return { connect: function () {}, disconnect: function () {} }; }
function makeCtx(failAt, probe) {
  return {
    sampleRate: 48000,
    state: "running",
    destination: {},
    close: function () { return Promise.resolve(); },
    createMediaStreamSource: function (stream) {
      probe("source");
      if (failAt === "source") throw new Error("source failed");
      return node();
    },
    createScriptProcessor: function () {
      probe("processor");
      if (failAt === "processor") throw new Error("processor failed");
      return { connect: function () {}, disconnect: function () {}, onaudioprocess: null };
    },
    createGain: function () {
      probe("gain");
      if (failAt === "gain") throw new Error("gain failed");
      return { gain: { value: 1 }, connect: function () {}, disconnect: function () {} };
    }
  };
}
function run(failAt) {
  feedback = [];
  const stops = [];
  const track = {
    readyState: "live",
    addEventListener: function (type) { if (type === "ended") track.endedBound = true; },
    stop: function () { stops.push(1); }
  };
  const stream = {
    getAudioTracks: function () { return [track]; },
    getTracks: function () { return [track]; }
  };
  voice.request = null;
  voice.phase = "idle";
  const req = {
    id: 1, cancelled: false, ctx: null, stream: null, sourceNode: null,
    processor: null, gain: null, chunks: [], frames: 0, sampleRate: 0, autoStop: null
  };
  voice.request = req;
  const probe = [];
  const ctx = makeCtx(failAt, function (step) { probe.push([step, req.stream === stream]); });
  req.ctx = ctx;
  beginCapture(req, stream);
  return {
    trackStops: stops.length,
    reqStream: req.stream === null ? null : (req.stream === stream ? "stream" : "other"),
    streamAtNodeCreation: probe.map(function (p) { return p[1]; }),
    phase: voice.phase,
    requestCleared: voice.request === null,
    feedback: feedback,
    endedBound: !!track.endedBound,
    autoStop: req.autoStop
  };
}
const out = {
  source_fail: run("source"),
  processor_fail: run("processor"),
  gain_fail: run("gain"),
  ok: run(null)
};
console.log("<<RESULT>>" + JSON.stringify(out));
'''


def _begin_capture_scenario() -> dict:
    js = _assistant_js()
    parts = [
        '"use strict";',
        _js_function(js, "stopStream"),
        _js_function(js, "closeAudioContext"),
        _js_function(js, "cleanupVoiceRequest"),
        _js_function(js, "beginCapture"),
        _BEGIN_CAPTURE_HARNESS,
    ]
    return _run_node("\n".join(parts))


@pytest.mark.parametrize("case", ["source_fail", "processor_fail", "gain_fail"])
def test_begin_capture_releases_mic_when_node_creation_fails(case):
    res = _begin_capture_scenario()[case]
    assert res["streamAtNodeCreation"] == [True] * len(res["streamAtNodeCreation"]), \
        f"创建节点前 req.stream 必须已赋值：{res}"
    assert res["trackStops"] == 1, f"节点创建失败后必须 stop 已取得的麦克风轨道：{res}"
    assert res["reqStream"] is None, f"清理后 req.stream 应置空：{res}"
    assert res["requestCleared"] is True and res["phase"] == "idle", res
    assert any("无法启动录音" in x for x in res["feedback"]), res["feedback"]


def test_begin_capture_normal_path_still_records():
    res = _begin_capture_scenario()["ok"]
    assert res["streamAtNodeCreation"] == [True, True, True], res
    assert res["reqStream"] == "stream", res
    assert res["phase"] == "recording", res
    assert res["requestCleared"] is False, res
    assert res["trackStops"] == 0, res
    assert res["endedBound"] is True, "仍须监听轨道 ended 处理录音中断"
    assert res["autoStop"] == 1, "仍须设置最长录音自动结束定时器"
    assert res["feedback"] == [], res
