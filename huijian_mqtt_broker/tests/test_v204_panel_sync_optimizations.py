"""v2.0.4：Web 面板同步优化（A 内嵌状态 / C 并行探针 / D DOM 写入去重）。

A：`/devices` 的实体列表直接带 state/attributes，面板不再拉全量 `/states`；
   老集成（实体无 `state` 键）仍回退原路径。
C：状态四探针、状态/hub/条目集合、手动刷新的三探针全部并行。
D：textContent/className/value/attribute 值没变就不写。

本文件钉的是**行为与协议形状**，不是实现字符串：A 用 node 真跑内嵌/回退
两条路径，C 用并发计数器证明四探针同时起飞，D 用带写入计数的假 DOM。
"""
import re
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
JS = (ROOT / "www" / "js" / "huijian.js").read_text(encoding="utf-8")


def _body(name):
    hits = [m.start() for m in re.finditer(
        r"(?:async\s+)?function\s+" + re.escape(name) + r"\s*\(", JS)]
    assert len(hits) == 1, "函数 %s 出现 %d 次（应为 1）" % (name, len(hits))
    i = hits[0]
    j = JS.index("{", i)
    depth = 0
    for k in range(j, len(JS)):
        if JS[k] == "{":
            depth += 1
        elif JS[k] == "}":
            depth -= 1
            if depth == 0:
                return JS[i:k + 1]
    raise AssertionError("函数 %s 花括号不配平" % name)


def _node():
    import os
    import shutil
    for cand in (os.environ.get("NODE_BIN"), shutil.which("node"), shutil.which("node.exe")):
        if cand:
            return cand
    raise AssertionError("node 不可用")


def _run_node(script):
    node = _node()
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "panel_v204.js"
        p.write_text(script, encoding="utf-8")
        r = subprocess.run([node, str(p)], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=60)
    assert r.returncode == 0, "node 真跑失败：\n%s\n%s" % (r.stdout, r.stderr)
    assert "OK" in r.stdout, "node 没走到通过标记：\n%s%s" % (r.stdout, r.stderr)


# ══════════════ A-后端：实体视图内嵌 state/attributes ══════════════
def test_entity_view_embeds_state_and_attributes():
    from custom_components.window_controller_gateway import api

    class _State:
        state = "open"
        attributes = {"position": 65, "position_capable": True}

    class _States:
        def get(self, entity_id):
            return _State() if entity_id == "cover.abc" else None

    ent = SimpleNamespace(entity_id="cover.abc", domain="cover",
                          unique_id="GW1_DEV1_cover")
    view = api._entity_view(SimpleNamespace(states=_States()), ent)

    assert view["entity_id"] == "cover.abc"
    assert view["domain"] == "cover"
    assert view["unique_id"] == "GW1_DEV1_cover"
    assert view["state"] == "open"
    assert view["attributes"] == {"position": 65, "position_capable": True}


def test_entity_view_keeps_state_key_when_entity_has_no_state():
    """`state` 键必须恒存在（None）——它是面板判断"还需要不要拉 /states"的能力标记。"""
    from custom_components.window_controller_gateway import api

    ent = SimpleNamespace(entity_id="button.x", domain="button", unique_id="u")
    view = api._entity_view(SimpleNamespace(), ent)

    assert "state" in view and view["state"] is None
    assert "attributes" in view and view["attributes"] == {}


# ══════════════ A-前端：内嵌优先 / 老集成回退 ══════════════
def test_find_entity_state_prefers_embedded_and_falls_back():
    script = """
const DOMAIN = 'window_controller_gateway';
""" + "\n".join(_body(n) for n in (
        "deviceSnOf", "findEntityByUniqueId", "payloadHasStates", "findEntityState",
    )) + """
let bad = [];
function want(cond, msg) { if (!cond) bad.push(msg); }

const embedded = {
  identifiers: [[DOMAIN, 'DEV1']],
  entities: [{entity_id: 'cover.dev1', domain: 'cover',
              unique_id: 'GW1_DEV1_cover', state: 'open',
              attributes: {position: 65, position_capable: true}}],
};
want(payloadHasStates([embedded]) === true, '内嵌 state 未识别为能力响应');
const e = findEntityState(embedded, 'cover', 'cover', []);
want(e && e.state === 'open' && e.attributes.position === 65,
     '内嵌 state 没有优先使用: ' + JSON.stringify(e));

// 老集成形态：实体没有 state 键 → 必须回退 states 数组
const legacy = {
  identifiers: [[DOMAIN, 'DEV1']],
  entities: [{entity_id: 'cover.dev1', domain: 'cover',
              unique_id: 'GW1_DEV1_cover'}],
};
want(payloadHasStates([legacy]) === false, '老响应被误判成内嵌能力');
const l = findEntityState(legacy, 'cover', 'cover',
  [{entity_id: 'cover.dev1', state: 'closed', attributes: {position: 0}}]);
want(l && l.state === 'closed', '老响应没有回退 states 数组: ' + JSON.stringify(l));

// 内嵌但该实体当前无状态 → null（不能造一个空壳状态骗渲染）
const noState = {
  identifiers: [[DOMAIN, 'DEV1']],
  entities: [{entity_id: 'cover.dev1', domain: 'cover',
              unique_id: 'GW1_DEV1_cover', state: null, attributes: {}}],
};
want(findEntityState(noState, 'cover', 'cover', []) === null,
     'state=null 时返回了空壳对象（会渲染成 状态: null）');

if (bad.length) { console.log('内嵌/回退不符: ' + bad.join(' / ')); process.exit(1); }
console.log('OK');
"""
    _run_node(script)


def test_panel_only_fetches_states_for_legacy_payload():
    """两条刷新路径都必须有 `payloadHasStates` 判据，不许无条件拉 /states。"""
    for name in ("loadGatewayDevices", "_updateGatewayDevicesNow"):
        body = _body(name)
        assert "payloadHasStates(devices)" in body, \
            "%s 没有识别内嵌状态能力" % name
        assert "if (!embeddedStates)" in body, \
            "%s 没有按能力决定是否拉 /states" % name
        assert "/states" in body, \
            "%s 连回退路径都没有（老集成会全空）" % name


# ══════════════ C：四探针并行 ══════════════
def test_check_service_status_probes_run_in_parallel():
    script = """
const INGRESS_BASE = '';
let active = 0, maxActive = 0;
async function fetchT(url) {
  active++; maxActive = Math.max(maxActive, active);
  await new Promise(r => setTimeout(r, 20));
  active--;
  if (url.indexOf('api/status') >= 0) return {ok: true, json: async () => ({status: 'running'})};
  if (url.indexOf('api/integration') >= 0) return {ok: true, json: async () => ({installed: true, version: '2.0.4'})};
  if (url.indexOf('api/broker') >= 0) return {ok: true, json: async () => ({clients: 1})};
  return {ok: true, json: async () => ([{domain: 'mqtt', state: 'loaded'}])};
}
function setStatusDot() {}
const document = {getElementById: () => null};
""" + "\n".join(_body(n) for n in (
        "_probeBrokerStatus", "_probeIntegrationInstalled",
        "_probeBrokerClients", "_probeHaMqttChannel",
        "setTextIfChanged", "setClassIfChanged", "updateStatusSummary",
        "checkServiceStatus",
    )) + """
(async () => {
  await checkServiceStatus();
  if (maxActive < 4) {
    console.log('四探针没有并行：maxActive=' + maxActive);
    process.exit(1);
  }
  console.log('OK');
})();
"""
    _run_node(script)


def test_silent_refresh_and_refresh_all_parallelize_top_level():
    silent = _body("silentRefresh")
    assert "Promise.all([" in silent, "silentRefresh 顶层的状态/hub/条目探针仍串行"
    assert "_entrySetNeedsRebuild()" in silent, "条目集合检测没有并行入口"
    manual = _body("refreshAll")
    assert "Promise.all([" in manual, "refreshAll 仍串行等待状态/hub/网关"
    assert "loadGateways()" in manual and "loadRemoteControl()" in manual


# ══════════════ D：DOM 写入去重 ══════════════
def test_dom_helpers_skip_unchanged_writes():
    script = """
""" + "\n".join(_body(n) for n in (
        "setTextIfChanged", "setClassIfChanged", "setValueIfChanged", "setAttrIfChanged",
    )) + """
let bad = [];
function want(cond, msg) { if (!cond) bad.push(msg); }
function mkEl() {
  let _text = '', _cls = '', _val = '', _attrs = {};
  const writes = {text: 0, cls: 0, val: 0, attr: 0};
  return {
    writes,
    get textContent() { return _text; },
    set textContent(v) { _text = v; writes.text++; },
    get className() { return _cls; },
    set className(v) { _cls = v; writes.cls++; },
    get value() { return _val; },
    set value(v) { _val = v; writes.val++; },
    getAttribute(n) { return _attrs[n]; },
    setAttribute(n, v) { _attrs[n] = v; writes.attr++; },
  };
}
const el = mkEl();
setTextIfChanged(el, '状态: 打开');
setTextIfChanged(el, '状态: 打开');
want(el.writes.text === 1, 'textContent 同值重复写: ' + el.writes.text);
setTextIfChanged(el, '状态: 关闭');
want(el.writes.text === 2, 'textContent 变化没写: ' + el.writes.text);

setClassIfChanged(el, 'badge badge-ok');
setClassIfChanged(el, 'badge badge-ok');
want(el.writes.cls === 1, 'className 同值重复写: ' + el.writes.cls);

setValueIfChanged(el, '65');
setValueIfChanged(el, 65);
want(el.writes.val === 1, 'value 同值重复写: ' + el.writes.val);
setValueIfChanged(el, 66);
want(el.writes.val === 2, 'value 变化没写: ' + el.writes.val);

setAttrIfChanged(el, 'data-devstate', 'open');
setAttrIfChanged(el, 'data-devstate', 'open');
want(el.writes.attr === 1, 'attribute 同值重复写: ' + el.writes.attr);

if (bad.length) { console.log('DOM 去重不符: ' + bad.join(' / ')); process.exit(1); }
console.log('OK');
"""
    _run_node(script)


def test_render_device_does_not_mistake_embedded_state_for_loading():
    """内嵌状态路径传的是 []，但 coverEntity 来自 /devices——不能显示「读取中…」。

    这是 A 最容易漏的消费点：滑块/位置在 renderDevice 首屏渲染，若 states=[] 就
    按读取失败处理，新集成每次整建都会丢滑块，直到下一次 loadDeviceState 也救不回。
    """
    body = _body("renderDevice")
    assert "(!states || states.length === 0) && !coverEntity" in body, \
        "renderDevice 仍用「数组空」判读取失败——内嵌状态首屏会显示读取中且滑块消失"


def test_load_device_state_uses_change_guards():
    body = _body("loadDeviceState")
    for helper in ("setTextIfChanged", "setClassIfChanged",
                   "setValueIfChanged", "setAttrIfChanged"):
        assert helper + "(" in body, "loadDeviceState 未使用 %s（2s 落定期仍会重复重绘）" % helper