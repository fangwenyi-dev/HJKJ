# -*- coding: utf-8 -*-
"""2026-12-19 复核 Web R2 四项的行为钉（V-5 / V-7 / V-10 / V-11）。

- V-5  默认 Melo(sid=0) 首次切 Kokoro 不得继承英文 af_maple(0)：非 Kokoro 档载入
        的 sid 不污染 _kokoroSid，Kokoro 默认 28(zf_044)；已存/本次已选 Kokoro
        嗓在切档再切回时保留。
- V-7  阈值编辑按 trigger 形态：below-only 只改 below（旧实现会写成区间/400）；
        above>=below 客户端先拦、集成 PUT 服务端 400；全空（任意变化触发）仍合法。
- V-10 模型页 ready（非 failed）优先显示就绪，进度/pill class/下载钮同一判据。
- V-11 设置页消费 `_env_override_keys` 显示覆盖提示（缺省隐藏），保存体不回写该键。

前端用 node 真跑摘出的函数（同 test_panel_state_rendering 口径）；集成侧因
homeassistant 不在测试环境，AST 摘出 `_validate_trigger` 与 `AutomationDeleteView`
在桩里执行（同 test_v1041_fixes / test_v1140_recheck_findings 先例）。
"""
import ast
import asyncio
import html as html_mod
import json
import logging
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

HERE = Path(__file__).resolve().parents[1]
WWW_PATH = HERE / "www" / "index.html"
MANAGE_PATH = HERE / "custom_components" / "huijian_ai" / "templates" / "manage.html"
API_PATH = HERE / "custom_components" / "huijian_ai" / "api.py"
NODE = shutil.which("node")


def _html() -> str:
    return WWW_PATH.read_text(encoding="utf-8")


def _run_node(js: str) -> dict:
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False,
                                     encoding="utf-8") as f:
        f.write(js)
        path = f.name
    try:
        r = subprocess.run([NODE, path], capture_output=True, text=True,
                           timeout=90, encoding="utf-8")
    finally:
        Path(path).unlink(missing_ok=True)
    assert r.returncode == 0, f"node 执行失败：{r.stderr[-1000:]}"
    line = [x for x in r.stdout.splitlines() if x.startswith("<<RESULT>>")]
    assert line, f"node 没产出结果：{r.stdout[-500:]}"
    return json.loads(line[-1][len("<<RESULT>>"):])


def _js_fn(html: str, name: str, is_async: bool = False) -> str:
    """摘顶格收尾的函数整块（本仓内联函数一律以列首 `}` 收尾）。"""
    kw = r"async function" if is_async else r"function"
    m = re.search(rf"\n{kw} {name}\([^\n]*\)\s*\{{.*?\n\}}\n", html, re.S)
    assert m, f"www/index.html 找不到 {name}（行为钉失去对象）"
    return m.group(0)


def _js_const(html: str, name: str) -> str:
    if name in ("ENV_OVERRIDE_FIELDS",):
        m = re.search(rf"const {name} = \{{.*?\n\}};", html, re.S)
    elif name in ("VOICES",):
        m = re.search(rf"const {name} = \[.*?\n\];", html, re.S)
    elif name in ("VOICE_TABLES", "VOICE_HINTS", "MODEL_STATE_CN", "MODEL_NAMES"):
        m = re.search(rf"const {name} = \{{.*?\}};", html, re.S)
    else:
        m = re.search(rf"const {name} = [^\n]+", html)
    assert m, f"www/index.html 找不到常量 {name}"
    return m.group(0)


_HARNESS_HEAD = r'''
"use strict";
class El {
  constructor(){ this.checked=false; this.style={}; this.textContent=""; this.placeholder="";
    this.dataset={}; this.disabled=false; this.children=[]; this._html=""; }
  appendChild(c){ this.children.push(c); }
  querySelectorAll(){ return []; }
  set innerHTML(v){ this._html=String(v); this.children=[]; }
  get innerHTML(){ return this._html; }
}
class Sel extends El {
  constructor(){ super(); this.options=[]; this._val=""; }
  add(o){
    const opt = {text:String(o.text), value:String(o.value), dataset:{}};
    if (o.dataset) Object.assign(opt.dataset, o.dataset);
    opt.remove = () => { this.options = this.options.filter(x => x !== opt); };
    this.options.push(opt);
  }
  set innerHTML(v){ if (v === ""){ this.options=[]; this._val=""; } }
  get innerHTML(){ return ""; }
  set value(v){ const s=String(v); this._val=this.options.some(o=>o.value===s) ? s : ""; }
  get value(){ return this._val; }
  get selectedIndex(){ return this.options.findIndex(o=>o.value===this._val); }
}
class Opt { constructor(text, value){ this.text=String(text); this.value=String(value); } }
const els = Object.create(null);
const $ = sel => (els[sel] || (els[sel] = new El()));
els["#tts_sid"] = new Sel();
const Option = Opt;
function resetDOM(){
  for (const k of Object.keys(els)) delete els[k];
  els["#tts_sid"] = new Sel();
}
const toastLog = [];
const toast = m => { toastLog.push(String(m)); };
const esc0 = s => String(s??"").replace(/[&<>"]/g, c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
function pill(txt, cls){ return `<span class="pill ${esc0(cls)}">${esc0(txt)}</span>`; }
let currentSettings = null, currentModels = {};
const api = async function(path){
  if (path === "/api/settings") return currentSettings;
  if (path === "/api/models") return currentModels;
  if (path === "/api/tts/voices") return {preview: [], official_count: 103,
    per_voice_bytes: 1, injected: {}, dir: "/data/tts_voices"};
  return {};
};
const post = async function(){ return {}; };
const document = { createElement: tag => ({ tag, innerHTML: "" }) };
let S = null;
let _kokoroSid = null;
let _envOverrideKeys = [];
let _tvmeta = null;
let ttsFmt = "", ttsRate = 0;
function seedMusicPanel(){}
function syncNluWarn(){}
const tick = () => new Promise(r => setTimeout(r, 0));
'''

_HARNESS_SCENARIOS = r'''
function makeSettings(prov, sid, envKeys){
  const s = {
    tts: { provider: prov, sid: sid, speed: 1.25, cloud: {} },
    stt: { provider: "local_paraformer", local_model: "firered_aed", cloud: {} },
    nlu: {}, dialog: {}, spatial: {}, music: {}, llm: {}, security: {}, power: {}
  };
  if (envKeys !== undefined) s._env_override_keys = envKeys;
  return s;
}
async function switchTo(prov){ $("#tts_provider").value = prov; syncBoxes(); await tick(); }
async function runTtsCases(){
  const out = {};
  for (const prov of ["local_melo","local_matcha","cloud","local_bogus"]) {
    resetDOM();
    currentSettings = makeSettings(prov, 0, []);
    await loadSettings(); await tick();
    const loadedProv = $("#tts_provider").value;
    await switchTo("local_kokoro");
    const sid = $("#tts_sid");
    out["default_"+prov] = {loadedProv,
      value: sid.value,
      text: (sid.selectedIndex >= 0) ? sid.options[sid.selectedIndex].text : "",
      kokoro: _kokoroSid};
  }
  resetDOM(); currentSettings = makeSettings("local_kokoro", 5, []);
  await loadSettings(); await tick();
  const a = {value: $("#tts_sid").value, kokoro: _kokoroSid};
  await switchTo("local_melo");
  const b = {value: $("#tts_sid").value, kokoro: _kokoroSid};
  await switchTo("local_kokoro");
  const c = {value: $("#tts_sid").value, kokoro: _kokoroSid};
  out["retain_stored"] = {a, b, c};
  resetDOM(); currentSettings = makeSettings("local_melo", 0, []);
  await loadSettings(); await tick();
  await switchTo("local_kokoro");
  $("#tts_sid").value = "12";
  await switchTo("local_melo");
  const d = {value: $("#tts_sid").value, kokoro: _kokoroSid};
  await switchTo("local_kokoro");
  const e = {value: $("#tts_sid").value, kokoro: _kokoroSid};
  out["retain_picked"] = {d, e};
  // 上一次渲染停在未保存的 Kokoro(12)，重新载入后台保存的 Melo(0)：不得沿用旧 DOM 的 12
  resetDOM(); currentSettings = makeSettings("local_melo", 0, []);
  await loadSettings(); await tick();
  await switchTo("local_kokoro");
  $("#tts_sid").value = "12";
  currentSettings = makeSettings("local_melo", 0, []);
  await loadSettings(); await tick();
  const f = {value: $("#tts_sid").value, kokoro: _kokoroSid, prov: $("#tts_provider").value};
  await switchTo("local_kokoro");
  const g = {value: $("#tts_sid").value, kokoro: _kokoroSid};
  out["stale_reload"] = {f, g};
  // 反向钉：Kokoro 档自己明确存了 sid=0（af_maple）时必须照旧保留，不得被"一律 28"误伤
  resetDOM(); currentSettings = makeSettings("local_kokoro", 0, []);
  await loadSettings(); await tick();
  const k0sid = $("#tts_sid");
  out["explicit_kokoro_zero"] = {value: k0sid.value, kokoro: _kokoroSid,
    text: (k0sid.selectedIndex >= 0) ? k0sid.options[k0sid.selectedIndex].text : ""};
  return out;
}
async function runEnvCases(){
  resetDOM();
  currentSettings = makeSettings("local_melo", 0, ["stt.provider","power.unload_when_idle_min"]);
  currentSettings.stt.provider = "cloud";
  currentSettings.stt.cloud = {base_url: "https://example.invalid/v1", model: "m"};
  currentSettings.power.unload_when_idle_min = 15;
  await loadSettings(); await tick();
  const on = {
    sttDisplay: $("#sttEnvHint").style.display, sttText: $("#sttEnvHint").textContent,
    unloadDisplay: $("#unloadEnvHint").style.display, unloadText: $("#unloadEnvHint").textContent,
    sttValue: $("#stt_provider").value, unloadValue: $("#unload").value,
    names: envOverrideNames()
  };
  // 旧后端：字段整体缺省 → 正常隐藏
  resetDOM(); currentSettings = makeSettings("local_melo", 0, undefined);
  await loadSettings(); await tick();
  const off = {
    sttDisplay: $("#sttEnvHint").style.display, sttText: $("#sttEnvHint").textContent,
    unloadDisplay: $("#unloadEnvHint").style.display, unloadText: $("#unloadEnvHint").textContent,
    names: envOverrideNames()
  };
  resetDOM(); currentSettings = makeSettings("local_melo", 0, []);
  await loadSettings(); await tick();
  const empty = {sttDisplay: $("#sttEnvHint").style.display,
                 unloadDisplay: $("#unloadEnvHint").style.display};
  return {on, off, empty};
}
function runThresholdCases(){
  const tBelow = {entity_id: "sensor.t", below: 20};
  return {
    below: thresholdEditPlan(tBelow, "18"),
    above: thresholdEditPlan({entity_id: "sensor.t", above: 28}, "30"),
    both: thresholdEditPlan({entity_id: "sensor.t", above: 20, below: 28}, "21,27"),
    both_one_arg: thresholdEditPlan({entity_id: "sensor.t", above: 20, below: 28}, "21"),
    both_order: thresholdEditPlan({entity_id: "sensor.t", above: 20, below: 28}, "28,20"),
    both_equal: thresholdEditPlan({entity_id: "sensor.t", above: 20, below: 28}, "25,25"),
    below_two: thresholdEditPlan(tBelow, "18,28"),
    empty_trigger: thresholdEditPlan({entity_id: "sensor.t"}, "20"),
    below_nonnum: thresholdEditPlan(tBelow, "abc"),
    cancel: thresholdEditPlan(tBelow, "  "),
    fullwidth_comma: thresholdEditPlan({entity_id: "sensor.t", above: 20, below: 28}, "21，27")
  };
}
async function runModelCases(){
  resetDOM();
  currentModels = {
    tts_kokoro_multilang: {state: "pending", ready: true, pct: 37, detail: "重启后待校对"},
    tts_melo_zh_en: {state: "pending", ready: false, pct: 12, detail: "等待下载"},
    asr_firered_aed: {state: "failed", ready: true, detail: "校验失败"},
    asr_sensevoice_small: {state: "downloading", ready: false, pct: 50, detail: "下载中"},
    asr_firered_ctc: {state: "ready", ready: true, detail: ""}
  };
  await loadModels();
  return $("#modelTable tbody").children.map(c => c.innerHTML);
}
(async () => {
  const result = {
    tts: await runTtsCases(),
    env: await runEnvCases(),
    threshold: runThresholdCases(),
    models: await runModelCases()
  };
  console.log("<<RESULT>>" + JSON.stringify(result));
})();
'''


def _www_node_result() -> dict:
    if NODE is None:
        pytest.skip("本机无 node，前端行为跑不起来")
    html = _html()
    parts = [
        _js_const(html, "VOICES"),
        _js_const(html, "KOKORO_DEFAULT_SID"),
        _js_const(html, "VOICE_TABLES"),
        _js_const(html, "VOICE_HINTS"),
        _js_const(html, "TTS_SID_OWNER"),
        _js_const(html, "ENV_OVERRIDE_FIELDS"),
        _js_const(html, "MODEL_NAMES"),
        _js_const(html, "MODEL_STATE_CN"),
        _js_fn(html, "envOverrideNames"),
        _js_fn(html, "renderEnvOverrideHints"),
        _js_fn(html, "loadSettings", is_async=True),
        _js_fn(html, "syncBoxes"),
        re.search(r"const voiceEngine = \(\) => \{.*?\n\};", html, re.S).group(0),
        _js_fn(html, "renderVoiceTable"),
        _js_fn(html, "refreshVoicesPanel", is_async=True),
        _js_fn(html, "thresholdEditPlan"),
        _js_fn(html, "loadModels", is_async=True),
    ]
    js = _HARNESS_HEAD + "\n".join(parts) + "\n" + _HARNESS_SCENARIOS
    return _run_node(js)


# ── V-5：默认 Melo(sid=0) 首次切 Kokoro 不继承 af_maple(0) ─────────────
def test_v5_default_melo_switch_kokoro_uses_zf044():
    res = _www_node_result()["tts"]
    for prov in ("local_melo", "local_matcha", "cloud", "local_bogus"):
        row = res["default_" + prov]
        assert row["loadedProv"] != "local_kokoro"
        assert row["value"] == "28", (
            f"{prov} 载入(sid=0) 后切 Kokoro 仍带出 sid={row['value']}（0=英文 af_maple）")
        assert "zf_044" in row["text"], f"切 Kokoro 后显示的不是默认中文嗓：{row['text']}"
        assert row["kokoro"] == "28", f"_kokoroSid 被非 Kokoro 档 sid0 污染：{row['kokoro']}"


def test_v5_kokoro_choice_retained_across_switches():
    res = _www_node_result()["tts"]
    retain = res["retain_stored"]
    assert retain["a"] == {"value": "5", "kokoro": "5"}, \
        f"Kokoro 已存 sid=5 载入后未回显：{retain['a']}"
    assert retain["b"]["value"] == "0" and retain["b"]["kokoro"] == "5", \
        f"切到 Melo 后丢了 Kokoro 选择：{retain['b']}"
    assert retain["c"]["value"] == "5", \
        f"切回 Kokoro 丢了已选 sid：{retain['c']}"
    picked = res["retain_picked"]
    assert picked["d"]["kokoro"] == "12", f"同会话切档未记住新选 12：{picked['d']}"
    assert picked["e"]["value"] == "12", f"切回 Kokoro 未回到 12：{picked['e']}"


def test_v5_stale_dom_from_unsaved_kokoro_does_not_pollute_reload():
    res = _www_node_result()["tts"]["stale_reload"]
    assert res["f"]["prov"] == "local_melo" and res["f"]["kokoro"] == "28", \
        f"重新载入 Melo 时旧 DOM 的 Kokoro 选择盖掉了默认 28：{res['f']}"
    assert res["g"]["value"] == "28", f"随后切 Kokoro 应是 28：{res['g']}"


def test_v5_explicit_kokoro_sid_zero_still_honoured():
    """反向钉：Kokoro 档自己存了 sid=0（英文 af_maple）是用户的明确选择，必须保留。"""
    k0 = _www_node_result()["tts"]["explicit_kokoro_zero"]
    assert k0["value"] == "0" and k0["kokoro"] == "0", \
        f"Kokoro 档显式 sid=0 被误改成别的嗓：{k0}"
    assert "af_maple" in k0["text"], k0["text"]


# ── V-7：addon 面板阈值编辑按形态 ──────────────────────────────────────
def test_v7_threshold_edit_plan_follows_trigger_shape():
    th = _www_node_result()["threshold"]
    assert th["below"] == {"trigger": {"entity_id": "sensor.t", "below": 18}}, th["below"]
    assert "above" not in th["below"]["trigger"], \
        "below-only 被改写成区间（旧病：多出 above）"
    assert th["above"] == {"trigger": {"entity_id": "sensor.t", "above": 30}}, th["above"]
    assert "below" not in th["above"]["trigger"]
    assert th["both"] == {"trigger": {"entity_id": "sensor.t", "above": 21, "below": 27}}, th["both"]
    assert th["fullwidth_comma"] == th["both"], "全角逗号也应可分隔区间"
    for bad in ("both_one_arg", "both_order", "both_equal", "below_two",
                "empty_trigger", "below_nonnum"):
        assert "error" in th[bad] and "trigger" not in th[bad], \
            f"{bad} 应被拒而不是构造出错误 trigger：{th[bad]}"
    assert th["cancel"] == {}, f"空输入应取消不改：{th['cancel']}"


def test_v7_addon_row_edit_only_for_real_threshold():
    """空阈值（任意变化触发）没有可改的数值阈值：不给入口，处理器也不改。"""
    html = _html()
    assert "t.above!=null || t.below!=null" in html, "autoRowOps 仍给空阈值行挂改阈值入口"
    assert html.count("if(!hasA && !hasB) return;") >= 1


# ── V-7：集成 manage.html 客户端先挡 ───────────────────────────────────
_MANAGE_HARNESS = r'''
"use strict";
const els = {};
function el(v){ return {value: (v===undefined ? "" : String(v)), disabled: false, textContent: "", style: {}}; }
els.editAutoId = el("a1");
els.editAutoEntity = el("sensor.t");
els.editAutoAbove = el("");
els.editAutoBelow = el("");
els.autoEditSaveBtn = el("");
const document = { getElementById: id => els[id] || (els[id] = el("")) };
const toasts = [];
function showToast(msg, type){ toasts.push([String(msg), type]); }
const calls = [];
async function fetchWrite(url, opts){ calls.push({url, opts}); return { json: async () => ({success: true}) }; }
async function safeJson(resp){ return await resp.json(); }
function closeAutoEdit(){}
const AUTOS_API = "/api/huijian-ai/automations";
const setTimeout = () => 0;
const location = { reload(){} };
__FN__
async function runCase(above, below){
  els.editAutoAbove.value = above; els.editAutoBelow.value = below;
  els.autoEditSaveBtn.disabled = false; els.autoEditSaveBtn.textContent = "";
  toasts.length = 0; calls.length = 0;
  await saveAutoEdit();
  const sent = calls.length ? {url: calls[0].url, body: JSON.parse(calls[0].opts.body)} : null;
  return {sent, toasts: toasts.slice(), btnDisabled: els.autoEditSaveBtn.disabled};
}
(async () => {
  const out = {};
  out.below = await runCase("", "20");
  out.above_only = await runCase("28", "");
  out.both_valid = await runCase("20", "28");
  out.both_bad_order = await runCase("30", "20");
  out.both_equal = await runCase("28", "28");
  out.above_bad_number = await runCase("abc", "");
  out.below_bad_number = await runCase("", "abc");
  out.both_empty = await runCase("", "");
  console.log("<<RESULT>>" + JSON.stringify(out));
})();
'''


def test_v7_manage_client_validates_relation_and_keeps_empty():
    if NODE is None:
        pytest.skip("本机无 node，前端行为跑不起来")
    src = MANAGE_PATH.read_text(encoding="utf-8")
    m = re.search(r"async function saveAutoEdit\(\) \{.*?\n        \}", src, re.S)
    assert m, "manage.html 找不到 saveAutoEdit"
    res = _run_node(_MANAGE_HARNESS.replace("__FN__", m.group(0)))
    assert res["below"]["sent"]["body"]["trigger"] == {"entity_id": "sensor.t", "below": 20}, \
        f"below-only 保存被多带了 above：{res['below']}"
    assert res["above_only"]["sent"]["body"]["trigger"] == {"entity_id": "sensor.t", "above": 28}
    assert res["both_valid"]["sent"]["body"]["trigger"] == {
        "entity_id": "sensor.t", "above": 20, "below": 28}
    for bad in ("both_bad_order", "both_equal"):
        assert res[bad]["sent"] is None, f"{bad} 仍被发到服务端：{res[bad]}"
        assert res[bad]["btnDisabled"] is False
        assert any("高于值必须小于低于值" in t[0] for t in res[bad]["toasts"]), res[bad]
    for bad in ("above_bad_number", "below_bad_number"):
        assert res[bad]["sent"] is None, f"{bad} NaN 仍被发出去：{res[bad]}"
        assert any("有效数值" in t[0] for t in res[bad]["toasts"]), res[bad]
    assert res["both_empty"]["sent"]["body"]["trigger"] == {"entity_id": "sensor.t"}, \
        f"全空（任意变化触发）被客户端误拦：{res['both_empty']}"


# ── V-7：集成服务端 _validate_trigger + PUT 400 ─────────────────────────
class _BaseView:
    def json(self, data, status_code=200):
        return status_code, data


def _api_ns() -> dict:
    """AST 摘出 _validate_trigger 与 AutomationDeleteView，桩里执行（无 homeassistant）。"""
    src = API_PATH.read_text(encoding="utf-8")
    tree = ast.parse(src)
    ns = {
        "re": re, "html_mod": html_mod,
        "web": SimpleNamespace(Request=object),
        "HomeAssistantView": _BaseView,
        "_LOGGER": logging.getLogger("t.audit.web.r2"),
        "KEY_HASS": "hass",
    }
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in ("_js", "_validate_trigger"):
            exec(compile(ast.Module(body=[node], type_ignores=[]), "<api.py>", "exec"), ns)
        elif isinstance(node, ast.Assign) and any(
                getattr(t, "id", "") == "_TRIGGER_ENTITY_RE" for t in node.targets):
            exec(compile(ast.Module(body=[node], type_ignores=[]), "<api.py>", "exec"), ns)
        elif isinstance(node, ast.ClassDef) and node.name == "AutomationDeleteView":
            exec(compile(ast.Module(body=[node], type_ignores=[]), "<api.py>", "exec"), ns)
    return ns


def test_v7_validate_trigger_relation_and_empty_semantics():
    v = _api_ns()["_validate_trigger"]
    for ok in ({}, {"entity_id": "sensor.t"},
               {"entity_id": "sensor.t", "above": 20},
               {"entity_id": "sensor.t", "below": 20},
               {"entity_id": "sensor.t", "above": 20, "below": 28}):
        assert v(ok) == "", f"合法 trigger 被误拒：{ok} -> {v(ok)!r}"
    for bad in ({"entity_id": "sensor.t", "above": 28, "below": 28},
                {"entity_id": "sensor.t", "above": 30, "below": 20}):
        msg = v(bad)
        assert msg, f"恒假区间 above>=below 仍被接受：{bad}"
        assert "高于" in msg and "低于" in msg, f"拒绝文案不可读：{msg}"
    assert v({"entity_id": "sensor.t", "above": float("nan")}) == "above"
    assert v({"entity_id": "sensor.t", "below": float("inf")}) == "below"
    assert v({"entity_id": "sensor.t", "above": True}) == "above"


class _Req:
    def __init__(self, payload):
        self.payload = payload
        self.app = {"hass": object()}

    async def json(self):
        return self.payload


class _Store:
    def __init__(self):
        self.updated = []

    async def get_automation(self, automation_id):
        return {"automation_id": automation_id, "trigger": {"entity_id": "sensor.t"}}

    async def update_automation(self, automation_id, trigger, actions):
        self.updated.append((automation_id, trigger, actions))
        return True, "已更新"


class _Manager:
    async def async_refresh_tracked_entities(self):
        return None


def _put(ns: dict, payload: dict):
    store = _Store()
    ns["get_automation_store"] = lambda hass: store
    ns["get_automation_manager"] = lambda hass: _Manager()
    ns["_validate_automation_actions"] = lambda actions: ""
    view = ns["AutomationDeleteView"]()
    status, data = asyncio.run(view.put(_Req(payload), "a1"))
    return status, data, store


def test_v7_integration_put_400_on_inverted_interval_and_allows_empty():
    ns = _api_ns()
    for bad in ({"above": 30, "below": 20}, {"above": 28, "below": 28}):
        status, data, store = _put(ns, {"trigger": {"entity_id": "sensor.t", **bad}})
        assert status == 400, f"above>=below 仍被写端接受：{status} {data}"
        assert data["success"] is False
        assert "低于" in data["error"] and "高于" in data["error"], data["error"]
        assert store.updated == [], "被拒的 trigger 仍落库"
    status, data, store = _put(ns, {"trigger": {"entity_id": "sensor.t"}})
    assert status == 200 and data["success"] is True, f"全空 trigger 被误拒：{status} {data}"
    assert store.updated[0][1] == {"entity_id": "sensor.t"}
    status, data, store = _put(ns, {"trigger": {"entity_id": "sensor.t", "above": 28}})
    assert status == 200 and store.updated[0][1] == {"entity_id": "sensor.t", "above": 28}
    status, data, store = _put(ns, {"trigger": {"entity_id": "sensor.t", "above": 20, "below": 28}})
    assert status == 200 and store.updated[0][1] == {
        "entity_id": "sensor.t", "above": 20, "below": 28}
    status, data, store = _put(ns, {"trigger": {"entity_id": "sensor.t", "above": True}})
    assert status == 400 and store.updated == []


# ── V-10：模型页 ready 优先 ─────────────────────────────────────────────
def test_v10_model_page_ready_wins_over_pending_state():
    rows = _www_node_result()["models"]
    assert len(rows) == 5
    pending_ready, pending_wait, failed_ready, downloading, ready = rows
    assert 'class="pill ok">就绪<' in pending_ready, \
        f"{{state:'pending',ready:true}} 仍显示排队：{pending_ready}"
    assert "排队" not in pending_ready
    assert "37%" not in pending_ready, "已就绪还残留进度百分比（判据没同步）"
    assert "data-dl=" not in pending_ready, "已就绪仍摆下载按钮"
    assert 'data-del="tts_kokoro_multilang"' in pending_ready, "已下载模型应给删除入口"
    assert 'class="pill warn">排队<' in pending_wait and "下载" in pending_wait
    assert 'class="pill bad">失败<' in failed_ready and "就绪" not in failed_ready, \
        f"state=failed 不得被 ready 洗成就绪：{failed_ready}"
    assert "下载" in failed_ready, "failed 行应可重试下载"
    assert "下载中" in downloading and "50%" in downloading
    assert 'class="pill ok">就绪<' in ready and "data-dl=" not in ready
    assert 'data-del="asr_firered_ctc"' in ready, "已下载模型应给删除入口"


# ── V-11：env 覆盖提示与保存体隔离 ──────────────────────────────────────
def test_v11_env_override_hint_consumed_and_legacy_hidden():
    env = _www_node_result()["env"]
    on = env["on"]
    assert on["sttDisplay"] == "" and on["unloadDisplay"] == "", \
        f"被覆盖项的提示未显示：{on}"
    assert "该值由加载项配置覆盖" in on["sttText"], on["sttText"]
    assert "当前生效值" in on["sttText"] and "在此保存不会改变 Supervisor 配置" in on["sttText"]
    assert "STT 引擎" in on["sttText"] and "云端" in on["sttText"]
    assert "空闲卸载分钟" in on["unloadText"] and "15" in on["unloadText"], on["unloadText"]
    assert on["sttValue"] == "cloud" and int(on["unloadValue"]) == 15, \
        "masked 里的运行期覆盖值应原样回显在对应控件"
    assert on["names"] == ["STT 引擎", "空闲卸载分钟"]
    off = env["off"]
    assert off["sttDisplay"] == "none" and off["unloadDisplay"] == "none", \
        f"旧后端无 _env_override_keys 时提示应隐藏：{off}"
    assert off["sttText"] == "" and off["unloadText"] == "" and off["names"] == []
    assert env["empty"]["sttDisplay"] == "none" and env["empty"]["unloadDisplay"] == "none"


def test_v11_env_override_keys_not_written_back_in_save_body():
    html = _html()
    assert "Array.isArray(S._env_override_keys)" in html
    m = re.search(r"  const body = \{.*?\n  \};", html, re.S)
    assert m, "找不到保存体 const body（回归钉失去对象）"
    body = m.group(0)
    assert "_env_override_keys" not in body, "保存体把覆盖键写回后端"
    assert "...S" not in body and "Object.assign(body" not in body, "保存体不得整块展开 S"
    # 有覆盖时的保存 toast 不得再谎称「已保存并即时生效」
    i = html.index('const _ovr = envOverrideNames();')
    seg = html[i:i + 400]
    assert "已保存并即时生效" in seg and "仍由加载项配置覆盖" in seg, \
        "保存 toast 需按是否有覆盖分话术"
