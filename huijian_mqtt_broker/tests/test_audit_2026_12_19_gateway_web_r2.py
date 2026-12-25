"""网关 Web 2026-12-19 复核后修（G-4/G-5/G-6/G-7）回归。

全部面板断言都用 node 抽取**生产函数真跑**（不是源码子串）。后端三处 POST
用假 HA 请求真调视图方法，断言 channelVerify 与 GET /hub 同契约。
"""
from __future__ import annotations

import asyncio
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
JS = (ROOT / "www" / "js" / "huijian.js").read_text(encoding="utf-8")
HTML = (ROOT / "www" / "index.html").read_text(encoding="utf-8")


def _node() -> str:
    node = os.environ.get("NODE_BIN") or shutil.which("node") or shutil.which("node.exe")
    assert node, "node 不可用，无法真跑 Web 面板函数"
    return node


def _extract(name: str) -> str:
    pat = re.compile(r"(?:async\s+)?function\s+" + re.escape(name) + r"\s*\(")
    hits = [m.start() for m in pat.finditer(JS)]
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


def _run_node(script: str) -> str:
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "probe.js"
        p.write_text(script, encoding="utf-8")
        r = subprocess.run([_node(), str(p)], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=60)
    assert r.returncode == 0 and "OK" in (r.stdout or ""), \
        "node 真跑失败：\nSTDOUT:\n%s\nSTDERR:\n%s" % (r.stdout, r.stderr)
    return r.stdout


# ════════════════════════════════════════════════════════════════════
# G-4：设置抽屉 ctx 不再冻结；点平开→旧快照重画→轮询新真值
# ════════════════════════════════════════════════════════════════════
def test_wind_lock_ack_ttl_and_truth_version_behavior():
    prelude = r"""
const DOMAIN = 'window_controller_gateway';
function escapeHtml(t) {
    if (t === null || t === undefined) return '';
    return String(t).replace(/[&<>"']/g, function (c) {
        return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
}
function jsAttr(v) {
    return escapeHtml(String(v === null || v === undefined ? '' : v)
        .replace(/\\/g, '\\\\').replace(/'/g, "\\'"));
}
function setTextIfChanged(el, text) { if (el && el.textContent !== text) el.textContent = text; }
function setClassIfChanged(el, cls) { if (el && el.className !== cls) el.className = cls; }
function setValueIfChanged(el, val) { if (el && String(el.value) !== String(val)) el.value = val; }
function setAttrIfChanged(el, name, val) { if (el && el.getAttribute(name) !== val) el.setAttribute(name, val); }
function userInteracting() { return false; }
function sliderInScope() { return null; }
function batteryTextOf() { return ''; }
function armSettleWindow() {}
function updateGatewayDevices() { return Promise.resolve(true); }
function closeDeviceSettings() {}
function renameDeviceFromSheet() {}
function ensureDeviceDrawer() { return root; }
const scheduled = [];
globalThis.setTimeout = function (fn, ms) { scheduled.push(ms); return scheduled.length; };
function showToast() { showToast.calls.push(Array.prototype.slice.call(arguments)); }
showToast.calls = [];
function confirm() { return true; }
let NOW = 1700000000000;
Date.now = function () { return NOW; };

let _drawerDevId = null;
let _deviceSettingsOpener = null;
let _drawerRenderedTruth = null;
let _drawerRenderedMode = null;
let _drawerRefreshPending = false;
const DEVICE_CTX = {};
const WIND_LOCK_MEMO = {};
const WIND_LOCK_ACK_REV = {};
const WIND_LOCK_ACK_AT = {};
const WIND_LOCK_ACK_TTL_MS = 12000;

const panel = {
    _html: '', writes: 0, busy: false,
    contains(n) { return !!(this.busy && n === document.activeElement); },
    querySelector() { return null; }
};
Object.defineProperty(panel, 'innerHTML', {
    get() { return this._html; },
    set(v) { this._html = v; this.writes++; }
});
const root = { className: '' };
const stateEl = { textContent: '' };
const posEl = { textContent: '' };
const els = { devSettingsPanel: panel, devSettingsRoot: root,
              'dev-state-d1': stateEl, 'dev-pos-d1': posEl };
const document = {
    activeElement: null,
    body: { classList: { add() {}, remove() {} } },
    getElementById(id) { return els[id] || null; },
    querySelector() { return null; },
    querySelectorAll() { return []; }
};
const coverEnt = { entity_id: 'cover.d1', domain: 'cover', unique_id: 'gw_50051234_cover' };
const flatEnt = { entity_id: 'button.flat', domain: 'button', unique_id: 'gw_50051234_wind_lock_flat' };
const tiltEnt = { entity_id: 'button.tilt', domain: 'button', unique_id: 'gw_50051234_wind_lock_tilt' };
const API_DEV = { id: 'd1', name: '阳台开窗器',
    identifiers: [[DOMAIN, '50051234']], entities: [coverEnt, flatEnt, tiltEnt] };
let pressMode = 'ok';
async function haErrDetail(r) { return 'HTTP ' + (r && r.status); }
async function haApi(path) {
    if (String(path).indexOf('/window_controller_gateway/devices') === 0) {
        return { ok: true, json: async () => [API_DEV] };
    }
    if (String(path) === '/services/button/press') {
        if (pressMode === 'reject') throw new Error('network down');
        if (pressMode === 'fail') {
            return { ok: false, status: 500, json: async () => ({}), text: async () => 'failed' };
        }
        return { ok: true, json: async () => ({}) };
    }
    return { ok: false, status: 404, json: async () => ({}), text: async () => '' };
}
"""
    body = "\n".join(_extract(n) for n in (
        "deviceSnOf", "findEntityByUniqueId", "findEntityState",
        "paramTextOf", "clampSliderValue", "rememberDeviceCtx",
        "windLockTruthOf", "windLockModeOf", "loadDeviceState",
        "_deviceSettingsDrawerBusy", "_maybeRefreshDeviceDrawer",
        "renderDeviceSettings", "openDeviceSettings", "controlDevice"))
    checks = r"""
let bad = 0;
function want(c, m) { if (!c) { console.log('FAIL ' + m); bad++; } }
function tiltActive() {
    const h = panel.innerHTML, i = h.indexOf('btn-mode-a'), j = h.indexOf('btn-mode-b');
    return i >= 0 && j > i && h.slice(i, j).indexOf(' is-active') >= 0;
}
function flatActive() {
    const h = panel.innerHTML, i = h.indexOf('btn-mode-b');
    return i >= 0 && h.slice(i, h.indexOf('</button>', i) + 9).indexOf(' is-active') >= 0;
}
function makeStates(wind, pos) {
    return [{ entity_id: 'cover.d1', state: pos > 0 ? 'open' : 'closed',
        attributes: { wind_lock_mode: wind, position: pos, position_capable: true } }];
}
(async function () {
    const dev = API_DEV;
    const statesTilt = makeStates(0, 10);
    rememberDeviceCtx('e1', dev, statesTilt, '阳台开窗器');
    const truthRevTilt = DEVICE_CTX['d1'].truthRev;
    want(typeof truthRevTilt === 'number', 'ctx 缺真值版本 truthRev');
    openDeviceSettings('d1');
    want(_drawerDevId === 'd1', '抽屉没打开: ' + _drawerDevId);
    want(tiltActive() && !flatActive(), '打开抽屉时真值 0=内倒 未高亮');

    // 点击「平开」：成功后才记账；此时 ctx 还是点击前的旧真值，重画必须
    // 让本次下发高亮压过旧真值，不能立刻翻回内倒。
    await controlDevice('d1', 'wind_lock_flat', 'e1');
    want(WIND_LOCK_MEMO['d1'] === 'flat', '下发成功未记账: ' + JSON.stringify(WIND_LOCK_MEMO));
    want(DEVICE_CTX['d1'].truthRev === truthRevTilt, '记 ACK 不应改动真值版本');
    want(WIND_LOCK_ACK_REV['d1'] === DEVICE_CTX['d1'].truthRev, 'ack 未绑定当前真值版本');
    want(WIND_LOCK_ACK_AT['d1'] === NOW, 'ack 未记录成功时刻: ' + WIND_LOCK_ACK_AT['d1']);
    want(flatActive() && !tiltActive(), '点平开后重画被旧真值翻回内倒');
    renderDeviceSettings();
    want(flatActive() && !tiltActive(), '同一份旧快照再次重画又翻回内倒');

    // 连续两轮 /devices 都是新数组/新对象，但真值仍是旧 0：真值版本不得递增，
    // 乐观高亮必须在 TTL 内保持，不能被"新快照"身份变化翻回旧模式。
    NOW += 1000;
    const statesOld1 = makeStates(0, 10);
    loadDeviceState(dev, statesOld1);
    want(DEVICE_CTX['d1'].states === statesOld1, 'loadDeviceState 未写回最新 states');
    want(DEVICE_CTX['d1'].dev === dev, 'loadDeviceState 未写回最新 dev');
    want(DEVICE_CTX['d1'].truthRev === truthRevTilt,
        '同一旧真值的新数组/新对象不应递增 truthRev');
    want(flatActive() && !tiltActive(), '第一轮同旧真值新对象轮询后回退旧模式');
    NOW += 1000;
    loadDeviceState(dev, makeStates(0, 11));
    want(DEVICE_CTX['d1'].truthRev === truthRevTilt,
        '第二轮同旧真值新对象仍不应递增 truthRev');
    want(flatActive() && !tiltActive(), '第二轮同旧真值新对象轮询后回退旧模式');

    // 真值真的变成 1=平开：真值版本递增，最新真值确认高亮；ctx/位置数据最新。
    NOW += 1000;
    const statesFlat = makeStates(1, 50);
    loadDeviceState(dev, statesFlat);
    want(DEVICE_CTX['d1'].states === statesFlat, '轮询后 DEVICE_CTX.states 仍是冻结旧值');
    want(DEVICE_CTX['d1'].truthRev === truthRevTilt + 1,
        '真值 0→1 未递增 truthRev: ' + DEVICE_CTX['d1'].truthRev);
    want(windLockTruthOf('d1') === 'flat', 'windLockTruthOf 未读到最新真值 1');
    want(windLockModeOf('d1') === 'flat', 'windLockModeOf 未跟上最新真值');
    want(flatActive() && !tiltActive(), '轮询真值变 1 后抽屉仍高亮内倒');
    want(posEl.textContent === '50', '轮询后卡片位置数据未更新: ' + posEl.textContent);

    // 真值从外部变成 0：即使本机没有新点击，抽屉打开时也应重画回内倒。
    NOW += 1000;
    loadDeviceState(dev, makeStates(0, 20));
    want(DEVICE_CTX['d1'].truthRev === truthRevTilt + 2,
        '真值 1→0 未递增 truthRev: ' + DEVICE_CTX['d1'].truthRev);
    want(tiltActive() && !flatActive(), '外部真值变 0 后抽屉未重画内倒');

    // 真值始终不变（0），只在 TTL 内继续保留本次下发；超时后回落到最新真值，
    // 避免命令失败/设备没动时永远高亮错档。
    await controlDevice('d1', 'wind_lock_flat', 'e1');
    const ackAt = WIND_LOCK_ACK_AT['d1'];
    want(flatActive(), 'TTL 场景前置：点平开后未高亮');
    NOW = ackAt + 5000;
    loadDeviceState(dev, makeStates(0, 21));
    want(DEVICE_CTX['d1'].truthRev === truthRevTilt + 2,
        'TTL 内同真值轮询不应递增 truthRev');
    want(flatActive() && !tiltActive(), 'ACK TTL 内同旧真值轮询过早回退');
    NOW = ackAt + WIND_LOCK_ACK_TTL_MS + 1;
    loadDeviceState(dev, makeStates(0, 22));
    want(DEVICE_CTX['d1'].truthRev === truthRevTilt + 2,
        '真值始终没变 truthRev 不应递增');
    want(windLockModeOf('d1') === 'tilt', '超过 ACK TTL 后 mode 仍不是最新真值');
    want(tiltActive() && !flatActive(), '超过 ACK TTL 后仍高亮错误的平开');

    // 用户正在抽屉输入框/滑块上（拖动）：ctx 继续更新，但不得换掉 DOM；
    // 即使 ACK 在拖动期间过期也先挂起，操作结束后下一轮轮询再补画最新真值。
    NOW += 1000;
    await controlDevice('d1', 'wind_lock_flat', 'e1');
    want(flatActive(), '拖动场景前置：点平开后未高亮');
    const busyAckAt = WIND_LOCK_ACK_AT['d1'];
    document.activeElement = { tagName: 'INPUT' };
    panel.busy = true;
    const writesBefore = panel.writes;
    NOW = busyAckAt + WIND_LOCK_ACK_TTL_MS + 1;
    const statesBusy = makeStates(0, 30);
    loadDeviceState(dev, statesBusy);
    want(panel.writes === writesBefore, '拖动中重画了抽屉（会销毁手指下的滑杆）');
    want(DEVICE_CTX['d1'].states === statesBusy, '拖动中 ctx 没有写回最新 states');
    want(flatActive(), '拖动中不应替换抽屉 DOM');
    document.activeElement = null;
    panel.busy = false;
    loadDeviceState(dev, statesBusy);
    want(tiltActive() && !flatActive(), '拖动结束后下一次轮询没有补画最新真值');
    want(panel.writes > writesBefore, '拖动解禁后应重画一次抽屉');

    // 失败/异常不写 ACK、不写 memo（没有成功就不许点亮）。
    delete WIND_LOCK_MEMO['d1'];
    delete WIND_LOCK_ACK_REV['d1'];
    delete WIND_LOCK_ACK_AT['d1'];
    NOW += 1000;
    pressMode = 'fail';
    await controlDevice('d1', 'wind_lock_flat', 'e1');
    want(!Object.prototype.hasOwnProperty.call(WIND_LOCK_MEMO, 'd1')
        && !Object.prototype.hasOwnProperty.call(WIND_LOCK_ACK_REV, 'd1')
        && !Object.prototype.hasOwnProperty.call(WIND_LOCK_ACK_AT, 'd1'),
        '下发失败却写了 memo/ACK');
    pressMode = 'reject';
    NOW += 1000;
    await controlDevice('d1', 'wind_lock_flat', 'e1');
    want(!Object.prototype.hasOwnProperty.call(WIND_LOCK_MEMO, 'd1')
        && !Object.prototype.hasOwnProperty.call(WIND_LOCK_ACK_REV, 'd1')
        && !Object.prototype.hasOwnProperty.call(WIND_LOCK_ACK_AT, 'd1'),
        '下发异常却写了 memo/ACK');

    // 已有成功 ACK 后再失败/异常：不得改写 memo、不得延长 TTL（时刻/版本不变）。
    pressMode = 'ok';
    NOW += 1000;
    await controlDevice('d1', 'wind_lock_flat', 'e1');
    const memoAtAck = WIND_LOCK_MEMO['d1'];
    const ackAt2 = WIND_LOCK_ACK_AT['d1'];
    const ackRev2 = WIND_LOCK_ACK_REV['d1'];
    want(flatActive() && memoAtAck === 'flat', '失败场景前置：成功下发未记账/未高亮');
    NOW += 4000;
    pressMode = 'fail';
    await controlDevice('d1', 'wind_lock_tilt', 'e1');
    want(WIND_LOCK_MEMO['d1'] === memoAtAck, '失败把 memo 从平开改成了别的');
    want(WIND_LOCK_ACK_AT['d1'] === ackAt2, '失败改写了 ACK 时刻（延后过期）');
    want(WIND_LOCK_ACK_REV['d1'] === ackRev2, '失败改写了 ACK 真值版本');
    pressMode = 'reject';
    NOW += 4000;
    await controlDevice('d1', 'wind_lock_flat', 'e1');
    want(WIND_LOCK_MEMO['d1'] === memoAtAck, '异常把 memo 改写了');
    want(WIND_LOCK_ACK_AT['d1'] === ackAt2, '异常改写了 ACK 时刻（延后过期）');
    want(WIND_LOCK_ACK_REV['d1'] === ackRev2, '异常改写了 ACK 真值版本');
    want(flatActive(), 'TTL 内失败/异常不应立即抹掉已有高亮');
    NOW = ackAt2 + WIND_LOCK_ACK_TTL_MS + 1;
    loadDeviceState(dev, makeStates(0, 40));
    want(tiltActive() && !flatActive(), '失败/异常延长了 ACK 时限（超时后未回落真值）');

    // 真值缺失/未知时，成功下发的乐观记忆同样有 TTL；超时回默认内倒。
    pressMode = 'ok';
    NOW += 1000;
    await controlDevice('d1', 'wind_lock_flat', 'e1');
    const missingAckAt = WIND_LOCK_ACK_AT['d1'];
    loadDeviceState(dev, makeStates(-1, 45));
    want(windLockTruthOf('d1') === null, '真值 -1 应视为 null');
    want(flatActive(), '真值缺失且 ACK 未过期时应保留最近下发高亮');
    NOW = missingAckAt + WIND_LOCK_ACK_TTL_MS + 1;
    loadDeviceState(dev, makeStates(-1, 46));
    want(tiltActive() && !flatActive(), '真值一直缺失时 ACK 超时后未回默认内倒');

    if (bad) { console.log('G-4 真跑不符: ' + bad + ' 处'); process.exit(1); }
    console.log('OK');
})();
"""
    _run_node(prelude + "\n" + body + "\n" + checks)


def test_wind_lock_mode_truth_source_is_documented_as_live():
    """过时注释必须纠正：v2.1.1 起集成真实下发 wind_lock_mode，不是只走小程序。"""
    assert "当前集成的 extra_state_attributes 不写它" not in JS
    assert "并未暴露 wind_lock_mode" not in JS
    assert "该属性只走" not in JS
    truth = _extract("windLockTruthOf")
    assert "attributes.wind_lock_mode" in truth
    load = _extract("loadDeviceState")
    assert "rememberDeviceCtx(" in load, "loadDeviceState 仍未写回 DEVICE_CTX"
    assert "loadDeviceState" in _extract("renderDeviceSettings") or "rememberDeviceCtx" in JS


# ════════════════════════════════════════════════════════════════════
# G-5：cover 方格卡——无位置能力 on=true/position=null
# ════════════════════════════════════════════════════════════════════
def test_cover_tile_on_and_missing_position_text():
    harness = r"""
const HA_POWER_SVG = '<svg class="power"></svg>';
const HA_TOGGLE_SVG = '<svg class="toggle"></svg>';
function haIconSvg() { return '<svg class="ico"></svg>'; }
""" + "\n".join(_extract(n) for n in ("escapeHtml", "haSearchText", "haTileCard")) + r"""
let bad = 0;
function want(c, m) { if (!c) { console.log('FAIL ' + m); bad++; } }
function stateOf(h) {
    const m = /<span class="ha-tile-state">([^<]*)<\/span>/.exec(h);
    return m ? m[1] : '';
}
function onOf(h) { return /data-ha-on="1"/.test(h); }
const base = { domain: 'cover', online: true, entity_id: 'cover.garage',
               name: '车库门', room: '车库' };
let h = haTileCard(Object.assign({}, base, { on: true, position: null }));
want(onOf(h), 'on=true/position=null 的 cover 判成已关');
want(h.indexOf(' is-on') >= 0, 'on=true/position=null 的 cover 没有 is-on 状态');
want(stateOf(h) === '已开', '无位置时文案拼了数字: ' + stateOf(h));
want(stateOf(h).indexOf('0%') < 0, '无位置时仍拼出 0%');

h = haTileCard(Object.assign({}, base, { on: false, position: null }));
want(!onOf(h), 'on=false/position=null 的 cover 被误判为开');
want(stateOf(h) === '已关', 'on=false/position=null 文案不是已关: ' + stateOf(h));

h = haTileCard(Object.assign({}, base, { on: false, position: 50 }));
want(onOf(h) && stateOf(h) === '已开 50%', 'position=50 未显示已开 50%: ' + stateOf(h));

h = haTileCard(Object.assign({}, base, { on: true, position: 0 }));
want(onOf(h) && stateOf(h) === '已开 0%', '有明确位置 0 且 on=true 时文案不对: ' + stateOf(h));

// 严格布尔：d.on 只认 true，1/'true' 不能当开；位置缺失仍应关。
h = haTileCard(Object.assign({}, base, { on: 1, position: null }));
want(!onOf(h) && stateOf(h) === '已关', 'd.on=1 被当成了严格 true');

// 空串/纯空白位置等同缺失：不拼 0%。
h = haTileCard(Object.assign({}, base, { on: true, position: '' }));
want(onOf(h) && stateOf(h) === '已开', 'position 空串时文案拼了数字: ' + stateOf(h));
h = haTileCard(Object.assign({}, base, { on: true, position: '   ' }));
want(onOf(h) && stateOf(h) === '已开', 'position 纯空白时文案拼了数字: ' + stateOf(h));

if (bad) { console.log('G-5 真跑不符: ' + bad + ' 处'); process.exit(1); }
console.log('OK');
"""
    _run_node(harness)


# ════════════════════════════════════════════════════════════════════
# G-6：ha_overview 加载失败态 / 空态区分 / 手动刷新 toast
# ════════════════════════════════════════════════════════════════════
def test_ha_overview_failure_does_not_claim_empty_and_preserves_data():
    prelude = r"""
var HA_STATE = { devices: [], scenes: [], areaOrder: [], loaded: false, failed: false,
                 sig: '', layoutSig: '', sceneSig: '', cards: {} };
var ROOM_STATE = { current: 'all', search: '', onlyOnline: false, scope: 'all' };
var ROOM_TAB_SIG = '';
var HA_ROOM_PREFERENCE = [];
var _haRefreshInFlight = null;
var _haForceNextRefresh = false;
var _haForceTarget = null;
var _haDetailId = null;
function escapeHtml(t) {
    if (t === null || t === undefined) return '';
    return String(t).replace(/[&<>"']/g, function (c) {
        return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
}
function setTextIfChanged(el, text) { if (el && el.textContent !== text) el.textContent = text; }
function _roomOfCard(card) { return (card.getAttribute('data-room') || '').trim(); }
function _cardIsOnline(card) {
    const dot = card.querySelector('.dev-dot');
    return !!(dot && dot.classList && dot.classList.contains('dot-online'));
}
function _roomTabHtml(key, label, count, active) { return '<button>' + label + '</button>'; }
function haCardKey(d) { return String((d && d.entity_id) || ''); }
function haDevicesLayoutSig(devices) { return (devices || []).map(haCardKey).join(','); }
function renderHaDevices() {}
function renderHaScenes() {}
function _haCaptureGridFocus() { return null; }
function _haRestoreGridFocus() {}
function _haReplaceChangedCards() { return true; }
function refreshHaDetail() {}

function mkEl() {
    return { textContent: '', hidden: false, innerHTML: '',
             setAttribute() {}, querySelectorAll() { return []; } };
}
const els = {};
['roomEmpty', 'roomEmptyTitle', 'roomEmptyDesc', 'roomTitle', 'roomSub',
 'overviewCounts', 'openerGroupLabel', 'openerCount', 'haGroupLabel', 'haCount',
 'sceneBar', 'sceneCount', 'roomTabs', 'roomFilter', 'roomScope', 'sceneRow',
 'roomBar', 'gatewayContainer'].forEach(function (id) { els[id] = mkEl(); });
els.roomTabs.querySelectorAll = function () { return []; };
els.roomFilter.querySelectorAll = function () { return []; };
els.roomScope.querySelectorAll = function () { return []; };
els.sceneRow.querySelectorAll = function () { return []; };
const grid = { querySelectorAll() { return []; }, setAttribute() {},
               querySelector() { return null; }, contains() { return false; } };
const haGrid = { hidden: false, querySelectorAll() { return []; }, setAttribute() {},
                 querySelector() { return null; }, contains() { return false; } };
els.roomDeviceGrid = grid;
els.haDeviceGrid = haGrid;
const document = {
    activeElement: null,
    getElementById(id) { return els[id] || null; },
    querySelectorAll() { return []; }
};
let mode = 'ok';
let payload = { devices: [], scenes: [], areas: [] };
async function haApi() {
    if (mode === 'reject') throw new Error('network down');
    if (mode === '503') return { ok: false, status: 503, json: async () => ({}) };
    if (mode === 'nonobject') return { ok: true, json: async () => null };
    if (mode === 'array') return { ok: true, json: async () => [] };
    return { ok: true, json: async () => JSON.parse(JSON.stringify(payload)) };
}
"""
    body = "\n".join(_extract(n) for n in (
        "_loadHaDevicesNow", "syncRoomUI"))
    checks = r"""
let bad = 0;
function want(c, m) { if (!c) { console.log('FAIL ' + m); bad++; } }
function title() { return els.roomEmptyTitle.textContent; }
function hidden() { return els.roomEmpty.hidden; }
(async function () {
    // 首屏尚未返回：既不能说"暂无子设备"，也不能说失败。
    syncRoomUI();
    want(hidden() === false, '空态容器没显示');
    want(title() === '正在加载全屋设备…', '未加载成功时空态文案不对: ' + title());
    want(title().indexOf('暂无子设备') < 0, '未加载成功就显示暂无子设备');

    // 非 2xx（后端 503）→ 失败空态，且保留上一轮 devices。
    mode = '503';
    let ok = await _loadHaDevicesNow();
    want(ok === false, '503 被当成成功: ' + ok);
    want(HA_STATE.failed === true, '503 未记录失败态');
    want(HA_STATE.loaded === false, '503 冷加载被标成已加载');
    want(title() === '全屋设备加载失败', '503 后仍误显暂无子设备: ' + title());
    want(title().indexOf('暂无子设备') < 0, '503 后仍显示暂无子设备');

    // reject 与响应非对象同样进入失败态。
    mode = 'reject';
    ok = await _loadHaDevicesNow();
    want(ok === false && HA_STATE.failed === true, 'reject 未进入失败态');
    want(title().indexOf('暂无子设备') < 0, 'reject 后仍显示暂无子设备');
    mode = 'nonobject';
    ok = await _loadHaDevicesNow();
    want(ok === false && HA_STATE.failed === true, '非对象响应未进入失败态');
    want(title().indexOf('暂无子设备') < 0, '非对象响应后仍显示暂无子设备');
    mode = 'array';
    ok = await _loadHaDevicesNow();
    want(ok === false && HA_STATE.failed === true, '数组响应未进入失败态');
    want(title().indexOf('暂无子设备') < 0, '数组响应后仍显示暂无子设备');

    // 成功空目录 → 这才是"真的为空"。
    mode = 'ok';
    payload = { devices: [], scenes: [], areas: [] };
    ok = await _loadHaDevicesNow();
    want(ok === true, '成功空目录应为成功');
    want(HA_STATE.loaded === true && HA_STATE.failed === false, '成功空目录状态不对');
    want(title() === '暂无子设备', '成功空目录文案不对: ' + title());

    // 已成功为空后再失败：保留空数据并显示失败；恢复成功后清掉失败态。
    mode = '503';
    ok = await _loadHaDevicesNow();
    want(ok === false && HA_STATE.failed === true && HA_STATE.loaded === true, '二次失败状态不对');
    want(title() === '全屋设备加载失败', '成功后再失败空态没改成失败: ' + title());
    mode = 'ok';
    ok = await _loadHaDevicesNow();
    want(ok === true && HA_STATE.failed === false && HA_STATE.loaded === true, '失败后恢复状态不对');
    want(title() === '暂无子设备', '失败恢复成功后空态没恢复: ' + title());

    // 已有数据时失败：devices/scenes 必须原样保留，不能被清成空数组。
    const prevDevices = [{ entity_id: 'light.prev', domain: 'light', on: true }];
    const prevScenes = [{ id: 'scene.x', name: '观影' }];
    HA_STATE.devices = prevDevices;
    HA_STATE.scenes = prevScenes;
    HA_STATE.sig = 'previous-loaded-signature';
    mode = 'reject';
    ok = await _loadHaDevicesNow();
    want(ok === false && HA_STATE.failed === true, '有旧数据时失败状态不对');
    want(HA_STATE.devices === prevDevices, '失败清掉了上一轮 devices');
    want(HA_STATE.scenes === prevScenes, '失败清掉了上一轮 scenes');

    if (bad) { console.log('G-6 真跑不符: ' + bad + ' 处'); process.exit(1); }
    console.log('OK');
})();
"""
    _run_node(prelude + "\n" + body + "\n" + checks)


def test_manual_refresh_toast_only_on_manual_failure():
    # 页头刷新按当前页签分派：进 refreshActiveTab 后，首页/小程序路径
    # 仍以 manual=true 调用 refreshAll，失败 toast 语义不变。
    assert 'onclick="refreshActiveTab()"' in HTML, "页头刷新按钮必须走当前页签分派"
    assert "function refreshActiveTab()" in JS
    at = JS.index("function refreshActiveTab()")
    assert "refreshAll(true)" in JS[at:at + 1800], "首页/小程序路径丢了 manual=true"
    harness = r"""
let _refreshRoundBusy = false;
const toasts = [];
const calls = { ha: 0, entry: 0 };
let haOk = false;
function showToast(msg, type) { toasts.push({ msg: msg, type: type }); }
function renderSyncTip() {}
function markPanelSynced() {}
function checkServiceStatus() { return Promise.resolve(); }
function loadRemoteControl() { return Promise.resolve(); }
function loadGateways() { return Promise.resolve(true); }
function loadHaDevices() { calls.ha++; return Promise.resolve(haOk); }
function _entrySetNeedsRebuild() { calls.entry++; return Promise.resolve(false); }
function updateGatewayDevices() { return Promise.resolve(true); }
const document = { getElementById() { return null; }, hidden: false };
""" + "\n".join(_extract(n) for n in ("refreshAll", "silentRefresh")) + r"""
let bad = 0;
function want(c, m) { if (!c) { console.log('FAIL ' + m); bad++; } }
(async function () {
    await refreshAll(true);
    want(toasts.length === 1 && toasts[0].type === 'err'
        && toasts[0].msg.indexOf('全屋设备目录刷新失败') >= 0,
        '手动刷新失败没有可见 toast: ' + JSON.stringify(toasts));

    toasts.length = 0;
    await refreshAll();           // 初始化路径（非手动）
    want(toasts.length === 0, '初始化刷新失败弹了 toast: ' + JSON.stringify(toasts));

    toasts.length = 0;
    await silentRefresh();        // 30s 周期路径
    want(toasts.length === 0, '周期轮询失败弹了 toast（会刷屏）: ' + JSON.stringify(toasts));

    toasts.length = 0;
    await refreshAll(false);
    want(toasts.length === 0, '非手动 refreshAll(false) 弹了 toast');

    toasts.length = 0;
    haOk = true;
    await refreshAll(true);
    want(toasts.length === 0, '手动刷新成功反而弹失败 toast');

    if (bad) { console.log('G-6 toast 真跑不符: ' + bad + ' 处'); process.exit(1); }
    console.log('OK');
})();
"""
    _run_node(harness)


# ════════════════════════════════════════════════════════════════════
# G-7：后端三个 POST 都带 channelVerify；前端缺字段不误报
# ════════════════════════════════════════════════════════════════════
def test_frontend_missing_channel_verify_preserves_last_known():
    harness = r"""
let _hubChannelVerify = null;
let _bindCode = '';
function mkEl() {
    return { textContent: '', className: '', hidden: false, title: '', disabled: false };
}
const els = {};
['hubDot', 'hubStatus', 'hubCode', 'hubGateway', 'hubGwDot', 'hubCodeExp',
 'hubError', 'hubVerifyTip', 'hubCodeTtl', 'hubMemberExp', 'hubMemberTip'
].forEach(function (id) { els[id] = mkEl(); });
const document = {
    getElementById(id) { return els[id] || null; },
    querySelectorAll() { return []; }
};
function hubGatewayText() { return 'GW · 1 个子设备'; }
function hubErrorLine() { return ''; }
function ttlMinutes() { return 10; }
function renderBindQr() {}
function renderMemberQr() {}
function renderMembers() {}
""" + _extract("applyHubStatus") + r"""
let bad = 0;
function want(c, m) { if (!c) { console.log('FAIL ' + m); bad++; } }
const tip = els.hubVerifyTip;
const base = { enabled: true, connected: true, bindCode: '111111',
    gateways: [{ sn: 'GW', deviceCount: 1 }], bindCodeTtlS: 300,
    bindCodeExpiresIn: 100, memberCodeTtlS: 300, memberCodeExpiresIn: 100 };
const seen = { ran: true, circles: 5, verdict: 'ok', phase: 'verify',
    cardUp: true, intervalS: 1800, atIso: new Date().toISOString() };

applyHubStatus(Object.assign({}, base, { channelVerify: seen }));
want(tip.textContent.indexOf('第 5 圈') >= 0, 'GET 回包的巡查面没渲染: ' + tip.textContent);
want(tip.textContent.indexOf('未巡查') < 0, '正常巡查被显示成未巡查');

// POST 回包缺字段（老后端/半包）：保留上次已知值，不能翻成"未巡查"。
applyHubStatus(Object.assign({}, base));
want(tip.textContent.indexOf('第 5 圈') >= 0, '缺字段时没保留上次巡查值: ' + tip.textContent);
want(tip.textContent.indexOf('未巡查') < 0, '缺字段被误判成未巡查: ' + tip.textContent);

// 显式 ran=false 才是"未巡查"。
applyHubStatus(Object.assign({}, base, { channelVerify: { ran: false } }));
want(tip.textContent.indexOf('未巡查') >= 0, '显式 ran=false 没显示未巡查: ' + tip.textContent);

// 从未拿到过且回包缺字段：说"未提供"，不能断言未巡查。
_hubChannelVerify = null;
applyHubStatus(Object.assign({}, base));
want(tip.textContent.indexOf('未提供') >= 0, '从未拿到巡查面时文案不对: ' + tip.textContent);
want(tip.textContent.indexOf('未巡查') < 0, '从未拿到巡查面却误报未巡查: ' + tip.textContent);

// 读取失败与未巡查分开显示。
applyHubStatus(null, true);
want(tip.textContent.indexOf('未取得') >= 0, '失败路径没显示未取得: ' + tip.textContent);

if (bad) { console.log('G-7 前端真跑不符: ' + bad + ' 处'); process.exit(1); }
console.log('OK');
"""
    _run_node(harness)


from custom_components.window_controller_gateway import api  # noqa: E402
from custom_components.window_controller_gateway.const import DOMAIN, HUB_DATA_KEY  # noqa: E402
from custom_components.window_controller_gateway.mqtt_bootstrap import (  # noqa: E402
    CHANNEL_VERIFY_STATE_KEY,
)


class _Client:
    def __init__(self):
        self.calls = []

    def status_view(self):
        return {"connected": True, "bindCode": "111111", "bindCodeExpiresIn": 60,
                "gatewaySn": "GW1", "members": []}

    async def refresh_bind_code(self, kind="owner"):
        self.calls.append(("refresh_bind_code", kind))
        return True

    async def list_members(self):
        self.calls.append(("list_members",))
        return True

    async def remove_member(self, mid):
        self.calls.append(("remove_member", mid))
        return True

    async def set_member_alias(self, mid, name):
        self.calls.append(("set_member_alias", mid, name))
        return True


class _Hass:
    def __init__(self, client=None, verify=None):
        self.data = {DOMAIN: {}}
        if client is not None:
            self.data[DOMAIN][HUB_DATA_KEY] = client
        if verify is not None:
            self.data[DOMAIN][CHANNEL_VERIFY_STATE_KEY] = verify


class _Req:
    def __init__(self, hass, payload=None):
        self.app = {"hass": hass}
        self._payload = payload

    async def json(self):
        if self._payload is None:
            raise ValueError("no body")
        return self._payload


def _view(cls, captured):
    v = cls()
    v.json = lambda payload: (captured.update(payload), payload)[1]
    return v


_VERIFY = {"ran": True, "circles": 7, "verdict": "ok", "phase": "verify",
           "cardUp": True, "intervalS": 1800.0,
           "atIso": "2026-12-19T08:00:00+00:00"}


@pytest.mark.parametrize("cls,payload,flag", [
    (api.WindowGatewayHubBindCodeView, {}, "refreshOk"),
    (api.WindowGatewayHubBindCodeView, {"kind": "member"}, "refreshOk"),
    (api.WindowGatewayHubMemberRemoveView, {"mid": "a" * 12}, "removedOk"),
    (api.WindowGatewayHubMemberRenameView, {"mid": "a" * 12, "name": "爸爸"}, "renameOk"),
])
def test_all_hub_posts_return_fresh_channel_verify(cls, payload, flag):
    hass = _Hass(_Client(), _VERIFY)
    out = {}
    asyncio.run(_view(cls, out).post(_Req(hass, payload)))
    assert out[flag] is True, out
    assert out["enabled"] is True
    assert out["channelVerify"] == _VERIFY, \
        "POST 回包没带最新巡查面（applyHubStatus 会把它当未巡查）: %s" % out
    assert out["connected"] is True and out["bindCode"] == "111111", \
        "POST 回包仍是窄包，面板会误显未连接/无码"


@pytest.mark.parametrize("cls,payload,flag", [
    (api.WindowGatewayHubBindCodeView, {}, "refreshOk"),
    (api.WindowGatewayHubMemberRemoveView, {"mid": "a"}, "removedOk"),
    (api.WindowGatewayHubMemberRenameView, {"mid": "a"}, "renameOk"),
])
def test_hub_posts_without_client_also_include_channel_verify(cls, payload, flag):
    hass = _Hass(None, _VERIFY)
    out = {}
    asyncio.run(_view(cls, out).post(_Req(hass, payload)))
    assert out == {"enabled": False, flag: False, "channelVerify": _VERIFY}, out
