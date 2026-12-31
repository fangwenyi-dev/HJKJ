# -*- coding: utf-8 -*-
"""v1.7.19 网页语音 / Web 管理两项已确认缺陷的回归钉。

W-1（Medium）网页语音把语义回复当失败、不播报：
    后端 Reply.ok 语义是「动作是否执行」；clarify（澄清追问，v1.7.17 裸空调
    本地澄清主路径）、fallback（NLU 关闭提示）、音乐/创建拒绝等解释类回复都是
    ok=false 的正常文本。renderReply 旧形对一切 ok=false 染红标「未成功」、
    不给播报按钮、自动 TTS 也只在 ok&&text 时触发。修法：把「本轮是否有可播报
    回复」(reply.text 非空) 与「动作是否执行」(ok) 解耦——clarify 用中性提示
    「需要你补充」，其它 ok=false 文本回复用偏警示的「未执行」，二者都允许播报；
    真正的传输/服务错误仍走 renderFailure。confirm/confirm_exec/confirm_cancel
    语义与退休逻辑、state.pendingConfirm 只认 ok&&confirm 的判定均不变。

W-2（Low）首次加载慢 GET 旧快照覆盖自动保存：
    loadSettings 旧形只在请求前后查 v2SettingsBusy()，没有版本守卫。首开
    ?tab=backend 时 GET 慢、用户先切 LLM 开关、POST 先完成 → 旧 GET 返回把
    复选框翻回旧值且档案 0 条。修法：loadSettings 捕获请求起点版本
    （window.v2SettingsRev），返回时版本已前进则整份丢弃快照（不写 DOM、不置
    settingsLoaded），v2 在途结束后重取一次；legacy STT/TTS/NLU 字段编辑也递增
    同一版本，受同一守卫保护。

行为测试从真实源码摘出函数在 node 中执行（同 test_audit_2026_12_29_web_fixes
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
    return WWW.joinpath(*parts).read_text(encoding="utf-8")


def _assistant_js() -> str:
    return _read("js", "assistant.js")


def _assistant_css() -> str:
    return _read("css", "assistant.css")


def _v2_js() -> str:
    return _read("js", "v2.js")


def _html() -> str:
    return _read("index.html")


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


# ── W-1：renderReply 行为（真实函数 + 桩 helper，只验决策逻辑） ──────────────
def _render_reply_scenario() -> dict:
    nums = "".join([
        '"use strict";\n',
        _js_function(_assistant_js(), "renderReply"), "\n",
        r"""
const calls = [];
function appendConfirmCard(task, text){ calls.push(["confirm", text]); }
function appendResultBlock(task, variant, labelText, iconName, bodyText){
  calls.push(["block", variant, labelText, iconName, bodyText]);
}
function appendTaskTools(task){ calls.push(["tools"]); }
function createTrace(lines){ calls.push(["trace", lines.length]); return {}; }
function mkTask(){
  const classes = new Set(["task-pending"]);
  const attrs = {};
  const dataset = {};
  return {
    dataset: dataset, attrs: attrs, _classes: classes,
    classList: { add: c => classes.add(c), remove: c => classes.delete(c),
                 contains: c => classes.has(c) },
    setAttribute: (k, v) => { attrs[k] = v; },
    querySelector: () => null,
    appendChild: () => {}
  };
}
function run(reply){
  calls.length = 0;
  const task = mkTask();
  renderReply(task, reply);
  const block = calls.find(c => c[0] === "block") || null;
  return {
    confirm: calls.some(c => c[0] === "confirm"),
    tools: calls.some(c => c[0] === "tools"),
    variant: block ? block[1] : null,
    label: block ? block[2] : null,
    body: block ? block[4] : null,
    kindDone: task._classes.has("task-done"),
    kindFailed: task._classes.has("task-failed"),
    kindClarify: task._classes.has("task-clarify"),
    kindNotice: task._classes.has("task-notice"),
    kindConfirm: task._classes.has("task-confirm"),
    pendingRemoved: !task._classes.has("task-pending"),
    ok: task.dataset.ok, source: task.dataset.source,
    busy: task.attrs["aria-busy"]
  };
}
const out = {
  clarify: run({ ok: false, source: "clarify", text: "你是要打开哪一台空调？", trace: [] }),
  clarify_empty: run({ ok: false, source: "clarify", text: "", trace: [] }),
  fallback: run({ ok: false, source: "fallback", text: "这句话我还不会", trace: [] }),
  reject: run({ ok: false, source: "music", text: "没有找到可用的播放器", trace: [] }),
  ok_no_text: run({ ok: false, source: "error", text: "", trace: [] }),
  normal: run({ ok: true, source: "t0", text: "好的，灯打开了", trace: [] }),
  confirm: run({ ok: true, source: "confirm", text: "确认打开客厅灯？", trace: [] }),
  confirm_exec: run({ ok: true, source: "confirm_exec", text: "已执行", trace: [] }),
  confirm_cancel: run({ ok: true, source: "confirm_cancel", text: "已取消", trace: [] }),
  traced: run({ ok: false, source: "clarify", text: "哪一台？", trace: ["a", "b"] })
};
console.log("<<RESULT>>" + JSON.stringify(out));
""",
    ])
    return _run_node(nums)


def test_w1_clarify_is_normal_speakable_reply_not_failure():
    res = _render_reply_scenario()
    c = res["clarify"]
    assert c["variant"] == "clarify" and c["label"] == "需要你补充", c
    assert c["tools"] is True, "clarify 必须给播报按钮"
    assert c["kindClarify"] is True and c["kindFailed"] is False, c
    assert c["ok"] == "false" and c["source"] == "clarify", c
    assert c["pendingRemoved"] is True and c["busy"] == "false", c
    # 澄清无文本时回落提示语，仍不是「未成功」。
    ce = res["clarify_empty"]
    assert ce["label"] == "需要你补充" and ce["variant"] == "clarify", ce
    assert ce["tools"] is False and ce["kindFailed"] is False, ce
    assert res["traced"]["tools"] is True, "带 trace 的 clarify 仍可播报"


def test_w1_other_ok_false_text_replies_are_notice_not_failed():
    res = _render_reply_scenario()
    for key in ("fallback", "reject"):
        r = res[key]
        assert r["variant"] == "notice" and r["label"] == "未执行", (key, r)
        assert r["label"] != "未成功", (key, r)
        assert r["tools"] is True, (key, r)
        assert r["kindNotice"] is True and r["kindFailed"] is False, (key, r)


def test_w1_ok_false_without_text_still_failed_and_no_tools():
    res = _render_reply_scenario()
    r = res["ok_no_text"]
    assert r["variant"] == "failed" and r["label"] == "未成功", r
    assert r["tools"] is False, "无文本不得给播报按钮"
    assert r["kindFailed"] is True, r


def test_w1_normal_and_confirm_semantics_unchanged():
    res = _render_reply_scenario()
    n = res["normal"]
    assert n["variant"] == "reply" and n["label"] == "助手回复" and n["tools"] is True, n
    assert n["kindDone"] is True and n["ok"] == "true", n
    c = res["confirm"]
    assert c["confirm"] is True and c["kindConfirm"] is True, c
    assert c["tools"] is True, "确认卡仍带播报（ok&&text）"
    ex = res["confirm_exec"]
    assert ex["variant"] == "executed" and ex["label"] == "已执行" and ex["tools"] is True, ex
    assert ex["kindDone"] is True, ex
    ca = res["confirm_cancel"]
    assert ca["variant"] == "canceled" and ca["label"] == "已取消" and ca["tools"] is True, ca
    assert ca["kindDone"] is True, ca


def test_w1_tools_and_auto_tts_gated_on_text_not_ok():
    js = _assistant_js()
    render = _js_function(js, "renderReply")
    assert "const hasText = !!(reply.text && reply.text.trim());" in render
    assert "if (hasText) appendTaskTools(task);" in render
    # 旧的「ok && reply.text 才给播报按钮」已不存在。
    assert "if (ok && reply.text) appendTaskTools(task);" not in render
    run_turn = _js_function(js, "runTurn")
    assert "if (state.ttsEnabled && reply.text) {" in run_turn, "自动播报只看文本"
    assert "if (state.ttsEnabled && reply.ok && reply.text)" not in run_turn
    # pendingConfirm 仍只认 ok && confirm；确认退休逻辑不变。
    assert "if (reply.ok && reply.source === 'confirm') {" in run_turn
    retire = _js_function(js, "confirmRetireModeForReply")
    assert "reply.source === 'confirm_exec'" in retire
    assert "reply.source === 'confirm_cancel'" in retire
    # 真正的传输/服务错误仍走 renderFailure（红「未成功」+ task-failed）。
    failure = _js_function(js, "renderFailure")
    assert "未成功" in failure and "task-failed" in failure


def test_w1_clarify_and_notice_have_neutral_and_warning_styles():
    css = _assistant_css()
    assert ".block-clarify {" in css
    assert ".block-clarify .result-label { color: var(--pale); }" in css
    assert ".block-notice {" in css
    assert ".block-notice .result-label .icon { color: var(--amber); }" in css
    # 失败红样式保留给真正的错误。
    assert ".block-failed .result-label .icon { color: var(--red); }" in css


# ── W-2：loadSettings 版本守卫行为（真实函数 + 桩 DOM/api） ──────────────────
def _load_settings_scenario() -> dict:
    nums = "".join([
        '"use strict";\n',
        _js_function(_html(), "loadSettings"), "\n",
        r"""
let S = null;
let _envOverrideKeys = [];
let ttsFmt = "", ttsRate = 0, _kokoroSid = "";
const TTS_SID_OWNER = "local_kokoro", KOKORO_DEFAULT_SID = "zf_044";
const domWrites = [];
function $(sel){ domWrites.push(sel);
  return { value: "", checked: false, dataset: {}, style: {}, placeholder: "" }; }
const toasts = [];
function toast(m){ toasts.push(String(m)); }
function seedMusicPanel(){} function syncBoxes(){} function syncNluWarn(){}
function renderEnvOverrideHints(){}
let rev = 0, busy = false, advanceRevDuringGet = false;
const window = { v2SettingsBusy: () => busy, v2SettingsRev: () => rev };
const snapshot = {
  stt: { provider: "local_paraformer", local_model: "firered_aed", cloud: {} },
  tts: { provider: "local_melo", sid: 0, speed: 1.25, cloud: {} },
  nlu: { enabled: true, corrections_extra: {} },
  dialog: {}, spatial: {}, music: {}, llm: { enabled: false },
  security: {}, power: {}, _env_override_keys: []
};
function api(path){
  if (advanceRevDuringGet) rev += 1;   // 模拟慢 GET 期间用户编辑/自动保存
  return Promise.resolve(snapshot);
}
(async () => {
  // 场景一：请求期间版本前进 → 整份丢弃，不写 DOM、不置 S。
  rev = 0; busy = false; advanceRevDuringGet = true; domWrites.length = 0; S = null;
  const discarded = await loadSettings();
  const caseDiscard = { returned: discarded, sSet: S !== null,
    domWrites: domWrites.length, rev: rev };
  // 场景二：版本未变 → 正常应用快照。
  rev = 0; busy = false; advanceRevDuringGet = false; domWrites.length = 0; S = null;
  const applied = await loadSettings();
  const caseApply = { returnedIsSnapshot: applied === snapshot, sSet: S !== null,
    domWrites: domWrites.length, rev: rev };
  // 场景三：在途自动保存（busy）→ 请求前直接返回旧 S，不发 GET、不写 DOM。
  rev = 0; busy = true; advanceRevDuringGet = false; domWrites.length = 0; S = null;
  const busyOut = await loadSettings();
  const caseBusy = { returned: busyOut, domWrites: domWrites.length };
  console.log("<<RESULT>>" + JSON.stringify({ caseDiscard, caseApply, caseBusy }));
})();
""",
    ])
    return _run_node(nums)


def test_w2_load_settings_discards_stale_snapshot_when_rev_advances():
    res = _load_settings_scenario()
    d = res["caseDiscard"]
    assert d["returned"] is None, "版本前进必须丢弃快照（返回 null，不置 settingsLoaded）"
    assert d["sSet"] is False and d["domWrites"] == 0, "丢弃时不得写 DOM/置 S"
    a = res["caseApply"]
    assert a["returnedIsSnapshot"] is True and a["sSet"] is True, a
    assert a["domWrites"] > 0, "版本未变时正常应用快照"
    b = res["caseBusy"]
    assert b["domWrites"] == 0, "在途保存时请求前即返回，不写 DOM"


def test_w2_load_settings_captures_rev_and_keeps_busy_guards():
    html = _html()
    ls = _js_function(html, "loadSettings")
    assert "window.v2SettingsRev" in ls, "必须经 window 暴露的只读访问器取版本"
    assert "const _rev0 =" in ls and "const _revNow =" in ls
    assert "_revNow !== _rev0" in ls and "if (!_mergeLegacy) return null;" in ls
    assert "v2SettingsLegacyRev" in ls and "v2SettingsManagerRev" in ls
    # 既有前后两道 busy 守卫保留（test_audit_2026_12_29_web_fixes 也钉这条）。
    assert ls.count("window.v2SettingsBusy") >= 2
    assert "S = _settings;" in ls and "return S;" in ls


def test_w2_v2_exposes_readonly_settings_rev_accessor():
    js = _v2_js()
    assert "window.v2SettingsRev = function () {" in js
    assert "return manager.settingsRev;" in js
    assert "window.v2SettingsBusy = function () {" in js
    assert "return manager.autosavePending > 0 || manager.busy;" in js


# ── W-2：ensureBackendLoaded 丢弃后在途结束重取一次（真实函数 + 桩） ─────────
def _backend_reload_scenario() -> dict:
    nums = "".join([
        '"use strict";\n',
        _js_function(_v2_js(), "ensureBackendLoaded"), "\n",
        "var backendReloadTimer = null;\n",
        _js_function(_v2_js(), "scheduleBackendReload"), "\n",
        r"""
let manager = { loaded: false, settingsRev: 0, autosavePending: 0, busy: false };
let settingsLoaded = false;
function managerEl(){ return {}; }
let loadCalls = 0;
const refreshCalls = [];
function loadSettingsOnce(){
  loadCalls += 1;
  if (loadCalls === 1) {
    // 首次载入期间用户切开关：版本前进、自动保存在途、旧快照被丢弃（null）。
    manager.settingsRev = 1;
    manager.autosavePending = 1;
    return Promise.resolve(null);
  }
  return Promise.resolve({ llm: { profiles: [{ id: "p" }] } });
}
function refreshManager(s){ refreshCalls.push(s); manager.loaded = true; settingsLoaded = true; }
function toast(){}
ensureBackendLoaded();
setTimeout(() => { manager.autosavePending = 0; }, 50);   // 自动保存完成
setTimeout(() => {
  console.log("<<RESULT>>" + JSON.stringify({
    loadCalls: loadCalls, refreshCalls: refreshCalls.length,
    loaded: manager.loaded, settingsLoaded: settingsLoaded, rev: manager.settingsRev
  }));
}, 700);
""",
    ])
    return _run_node(nums)


def test_w2_backend_reloads_once_after_inflight_autosave_settles():
    res = _backend_reload_scenario()
    assert res["loadCalls"] == 2, "丢弃后必须重取一次（不是永不加载，也不是叠加多次）"
    assert res["refreshCalls"] == 1, "在途结束后档案最终加载一次"
    assert res["loaded"] is True and res["settingsLoaded"] is True, res


def test_w2_backend_schedules_retry_on_rev_mismatch():
    js = _v2_js()
    backend = _js_function(js, "ensureBackendLoaded")
    assert "if (manager.settingsRev !== rev0) {" in backend
    assert "scheduleBackendReload();" in backend
    assert "loadSettingsOnce()" in backend
    assert "refreshManager(settings);" in backend
    sched = _js_function(js, "scheduleBackendReload")
    assert "if (backendReloadTimer) return;" in sched, "只排程一个重试，避免叠加"
    assert "if (manager.autosavePending > 0 || manager.busy) return;" in sched
    assert "ensureBackendLoaded();" in sched


def test_w2_legacy_stt_tts_nlu_edits_bump_same_version_guard():
    js = _v2_js()
    guard = _js_function(js, "bindLegacySettingsGuard")
    assert 'document.getElementById("tab-settings")' in guard
    assert 'settings.dataset.v2LegacyGuard === "1"' in guard
    assert 'settings.addEventListener("input", bump);' in guard
    assert 'settings.addEventListener("change", bump);' in guard
    assert 'bumpSettingsRev("legacy");' in guard
    assert "bindLegacySettingsGuard();" in js, "init 必须挂上 legacy 守卫"
