"""Web 面板 2026-12-19 审计 W10：轮询/刷新不再整片重建 + 对话框键盘可达。

核心行为（node 假 DOM 真跑生产函数，不是源码子串断言）：
1. 只有某个设备的 state 变化时：只替换该设备那张卡；未变卡节点（含控件/子节点）
   保持同一对象身份；未变卡上的焦点不丢；被替换卡上的焦点按
   data-ha-entity + data-ha-* 控件属性找回。
2. 结构变化（新增/删除设备、换组、顺序变）→ 整片重建，新卡出现/旧卡消失。
   房间变更属于卡片级变化：单卡替换并写入新 data-room，不整片重建。
3. 场景数组变化才重画场景栏；纯设备状态变化不动场景 DOM。
4. Escape 在 document 级 keydown 收口（不依赖焦点在 dialog 内）。
5. 详情关闭后焦点归还 opener；卡片被替换时按 entity 找回新卡。
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
JS = (ROOT / "www" / "js" / "huijian.js").read_text(encoding="utf-8")


def _node():
    node = os.environ.get("NODE_BIN") or shutil.which("node") or shutil.which("node.exe")
    assert node, "node 不可用，无法真跑 Web 面板函数"
    return node


def _extract(name: str, src: str = JS) -> str:
    pat = re.compile(r"(?:async\s+)?function\s+" + re.escape(name) + r"\s*\(")
    hits = [m.start() for m in pat.finditer(src)]
    assert len(hits) == 1, "函数 %s 出现 %d 次（应为 1）" % (name, len(hits))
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
# 1/2/3：网格按 entity 粒度 diff
# ════════════════════════════════════════════════════════════════════
def test_device_state_change_preserves_unchanged_nodes_and_focus():
    harness = r"""
let _haDetailId = null;
let _haForceNextRefresh = false;
let _haForceTarget = null;
const HA_STATE = { devices: [], scenes: [], areaOrder: [], loaded: false, sig: '',
                   layoutSig: '', sceneSig: '', cards: {} };
const HA_GROUP_ORDER = [
  ['cover', '窗帘'], ['light', '灯'], ['climate', '空调'], ['switch', '开关插座'],
  ['fan', '风扇'], ['media_player', '媒体'], ['lock', '门锁'], ['alarm', '安防'],
  ['sensor', '传感器'], ['binary_sensor', '感应器'], ['button', '按钮'],
  ['input_boolean', '快捷开关']
];
let _seq = 0;
function matchesSel(node, sel) {
  if (sel === '*') return true;
  if (sel.charAt(0) === '.') {
    return String(node.attrs['class'] || '').split(/\s+/).indexOf(sel.slice(1)) >= 0;
  }
  throw new Error('unsupported selector: ' + sel);
}
function mkNode(tag, attrs) {
  const n = {
    _id: ++_seq, tagName: String(tag).toUpperCase(), attrs: Object.assign({}, attrs || {}),
    children: [], parentNode: null,
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; },
    setAttribute(k, v) { this.attrs[k] = String(v); },
    hasAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k); },
    get attributes() {
      const o = this.attrs;
      return Object.keys(o).map(k => ({ name: k, value: String(o[k]) }));
    },
    appendChild(c) { c.parentNode = this; this.children.push(c); return c; },
    replaceChild(nw, old) {
      const i = this.children.indexOf(old);
      if (i < 0) throw new Error('replaceChild: not found');
      this.children[i] = nw; nw.parentNode = this; old.parentNode = null;
    },
    querySelectorAll(sel) {
      const out = [];
      (function walk(p) {
        for (const c of p.children) {
          if (matchesSel(c, sel)) out.push(c);
          walk(c);
        }
      })(this);
      return out;
    },
    querySelector(sel) { return this.querySelectorAll(sel)[0] || null; },
    contains(node) { let p = node; while (p) { if (p === this) return true; p = p.parentNode; } return false; },
    closest(sel) { let p = this; while (p) { if (matchesSel(p, sel)) return p; p = p.parentNode; } return null; },
    focus() { document.activeElement = this; },
    get isConnected() { let p = this; while (p) { if (p === grid) return true; p = p.parentNode; } return false; }
  };
  return n;
}
function tokenOf(d) {
  return 'CARD|' + (d.entity_id || '') + '|' + (d.state == null ? '' : d.state) + '|' +
         (d.room || '') + '|' + (d.name || '');
}
function buildCard(token) {
  const p = String(token).split('|');
  const card = mkNode('article', {
    'class': 'device-item ha-device', 'data-ha-entity': p[1], 'data-ha-type': 'light',
    'data-room': p[3] || '', 'data-ha-search': p[4] || ''
  });
  card.appendChild(mkNode('button', { 'data-ha-power': '1' }));
  return card;
}
function haDeviceCard(d) { return tokenOf(d); }
const grid = mkNode('div', { id: 'haDeviceGrid' });
let renderHaDevicesCalls = 0, renderHaScenesCalls = 0, syncRoomUICalls = 0;
const document = {
  activeElement: null,
  getElementById(id) { return id === 'haDeviceGrid' ? grid : null; },
  createElement() { return { set innerHTML(v) { this.firstElementChild = buildCard(v); } }; }
};
function renderHaDevices() {
  renderHaDevicesCalls++;
  grid.children = [];
  HA_STATE.devices.forEach(function (d) {
    const c = buildCard(haDeviceCard(d)); c.parentNode = grid; grid.children.push(c);
  });
  grid.hidden = HA_STATE.devices.length === 0;
  if (_haDetailId) refreshHaDetail();
}
function renderHaScenes() { renderHaScenesCalls++; }
function syncRoomUI() { syncRoomUICalls++; }
function refreshHaDetail() {}
let payload = { devices: [], scenes: [], areas: [] };
async function haApi() {
  return { ok: true, json: async function () { return JSON.parse(JSON.stringify(payload)); } };
}
""" + "\n".join(_extract(n) for n in (
        "haGroupOf", "haCardKey", "haDevicesLayoutSig", "_haFindCardByEntity",
        "_haFocusSig", "_haApplyFocusSig", "_haCaptureGridFocus",
        "_haRestoreGridFocus", "_haReplaceChangedCards", "_loadHaDevicesNow")) + r"""
let bad = 0;
function want(c, m) { if (!c) { console.log('FAIL ' + m); bad++; } }
function byEntity(entity) {
  return grid.querySelectorAll('.ha-device').filter(c => c.getAttribute('data-ha-entity') === entity)[0] || null;
}
(async function () {
  const a0 = { entity_id: 'light.a', domain: 'light', state: 'off', room: '客厅', name: '吸顶灯' };
  const b0 = { entity_id: 'light.b', domain: 'light', state: 'off', room: '客厅', name: '壁灯' };
  payload = { devices: [a0, b0], scenes: [], areas: [] };
  await _loadHaDevicesNow();
  want(renderHaDevicesCalls === 1, '首次渲染应整片建一次: ' + renderHaDevicesCalls);
  want(renderHaScenesCalls === 1, '首次渲染应建一次场景: ' + renderHaScenesCalls);
  const aCard0 = byEntity('light.a'), bCard0 = byEntity('light.b');
  const bBtn0 = bCard0.children[0];
  document.activeElement = bBtn0;

  // ── ① 仅 a 的 state 变：只换 a 的卡；b 的节点身份/焦点保持 ──
  payload = { devices: [Object.assign({}, a0, { state: 'on' }), b0], scenes: [], areas: [] };
  await _loadHaDevicesNow();
  want(renderHaDevicesCalls === 1, '纯状态变化触发了整片重建: ' + renderHaDevicesCalls);
  want(renderHaScenesCalls === 1, '纯设备状态变化碰了场景 DOM: ' + renderHaScenesCalls);
  const aCard1 = byEntity('light.a'), bCard1 = byEntity('light.b');
  want(bCard1 === bCard0, '未变卡节点身份丢失（innerHTML 整片重建了）');
  want(bBtn0.parentNode === bCard1, '未变卡里的控件节点身份丢失');
  want(document.activeElement === bBtn0, '未变卡上的焦点丢失');
  want(aCard1 !== aCard0, '变化了的卡没被替换');

  // ── ①-b 焦点在"被替换的那张卡"里：按 entity + 控件属性找回 ──
  document.activeElement = aCard1.children[0];
  payload = { devices: [Object.assign({}, a0, { state: 'off' }), b0], scenes: [], areas: [] };
  await _loadHaDevicesNow();
  const aCard2 = byEntity('light.a');
  want(aCard2 !== aCard1, '变化卡第二次应再被替换');
  want(document.activeElement === aCard2.children[0], '被替换卡上的焦点没有按 entity+控件属性找回');
  want(renderHaDevicesCalls === 1, '第二次纯状态变化仍不应整片重建');

  // ── ② 换房：卡片级变化（单卡替换 + 新 data-room），不整片重建 ──
  payload = { devices: [Object.assign({}, a0, { room: '主卧' }), b0], scenes: [], areas: [] };
  await _loadHaDevicesNow();
  const aCard3 = byEntity('light.a');
  want(aCard3 && aCard3.getAttribute('data-room') === '主卧', '换房后 data-room 没更新');
  want(renderHaDevicesCalls === 1, '换房触发了不必要的整片重建');
  want(byEntity('light.b') === bCard0, '换房波及了其它卡（节点身份丢失）');

  // ── ② 新增设备（结构变化）→ 整片重建，新卡出现 ──
  const c0 = { entity_id: 'light.c', domain: 'light', state: 'on', room: '主卧', name: '台灯' };
  payload = { devices: [Object.assign({}, a0, { room: '主卧' }), b0, c0], scenes: [], areas: [] };
  await _loadHaDevicesNow();
  want(renderHaDevicesCalls === 2, '新增设备应整片重建: ' + renderHaDevicesCalls);
  want(byEntity('light.c') !== null, '新增设备卡没出现');

  // ── ② 删除设备（结构变化）→ 整片重建，旧卡消失 ──
  payload = { devices: [b0, c0], scenes: [], areas: [] };
  await _loadHaDevicesNow();
  want(renderHaDevicesCalls === 3, '删除设备应整片重建: ' + renderHaDevicesCalls);
  want(byEntity('light.a') === null, '删除的设备卡仍在 DOM 里');

  // ── ② 顺序变化（结构变化）→ 整片重建 ──
  payload = { devices: [c0, b0], scenes: [], areas: [] };
  await _loadHaDevicesNow();
  want(renderHaDevicesCalls === 4, '组内顺序变化应整片重建: ' + renderHaDevicesCalls);

  // ── ③ 场景变化才重建场景；纯设备状态不碰场景 ──
  const before = renderHaDevicesCalls;
  payload = { devices: [c0, Object.assign({}, b0, { state: 'on' })],
              scenes: [{ id: 'scene.x', name: '观影', kind: 'scene', room: '客厅' }], areas: [] };
  await _loadHaDevicesNow();
  want(renderHaDevicesCalls === before, '仅场景变化却重建了设备网格');
  want(renderHaScenesCalls === 2, '场景数组变化没重建场景栏: ' + renderHaScenesCalls);
  // 同样 payload 再来一次：两处都不应再动
  await _loadHaDevicesNow();
  want(renderHaDevicesCalls === before && renderHaScenesCalls === 2, '相同 payload 又触发了渲染');

  if (bad) { console.log('W10 网格 diff 真跑不符: ' + bad + ' 处'); process.exit(1); }
  console.log('OK');
})();
"""
    _run_node(harness)


# ════════════════════════════════════════════════════════════════════
# 4：Escape（document 级，focus body 也生效，只在 sheet 打开时）
# ════════════════════════════════════════════════════════════════════
def test_escape_is_document_level_only_when_sheet_open():
    assert "document.addEventListener('keydown', _haEscCloseSheets);" in JS
    harness = r"""
const closed = [];
let open = { detail: true, gateway: false, settings: false };
function closeHaDetail() { closed.push('detail'); open.detail = false; }
function closeGatewaySheet() { closed.push('gateway'); open.gateway = false; }
function closeDeviceSettings() { closed.push('settings'); open.settings = false; }
function mkRoot(name) {
  return { classList: { contains(c) { return c === 'is-open' && open[name]; } } };
}
const document = {
  activeElement: { tagName: 'BODY' },   // 焦点不在任何 dialog 内
  getElementById(id) {
    return { haDetailRoot: mkRoot('detail'), gwSheetRoot: mkRoot('gateway'),
             devSettingsRoot: mkRoot('settings') }[id] || null;
  }
};
""" + _extract("_haEscCloseSheets") + r"""
let bad = 0;
function want(c, m) { if (!c) { console.log('FAIL ' + m); bad++; } }
_haEscCloseSheets({ key: 'Enter' });
want(closed.length === 0, '非 Escape 键也关了什么');
_haEscCloseSheets({ key: 'Escape' });
want(closed.join(',') === 'detail', 'focus=body 时 Escape 没关详情: ' + closed.join(','));
// 已关闭状态下再按：不应重复关、也不应误关别的
closed.length = 0;
_haEscCloseSheets({ key: 'Escape' });
want(closed.length === 0, '没开 sheet 时 Escape 不该做任何事');
open = { detail: false, gateway: true, settings: false };
_haEscCloseSheets({ key: 'Escape' });
want(closed.join(',') === 'gateway', '网关 sheet 打开时 Escape 没关它: ' + closed.join(','));
closed.length = 0;
open = { detail: false, gateway: false, settings: true };
_haEscCloseSheets({ key: 'Escape' });
want(closed.join(',') === 'settings', '设置抽屉打开时 Escape 没关它: ' + closed.join(','));
if (bad) { console.log('W10 Escape 真跑不符: ' + bad + ' 处'); process.exit(1); }
console.log('OK');
"""
    _run_node(harness)


# ════════════════════════════════════════════════════════════════════
# 5：关闭详情把焦点还给 opener（被替换的卡按 entity 找回）
# ════════════════════════════════════════════════════════════════════
def test_close_detail_restores_focus_to_opener_card():
    harness = r"""
let _haDetailId = null;
let _haDetailOpener = null;
const focusLog = [];
function mkCard(entity, connected) {
  return {
    entity: entity, isConnected: connected !== false,
    getAttribute(k) { return k === 'data-ha-entity' ? entity : null; },
    focus() { this.focused = true; focusLog.push(this.entity); }
  };
}
function haDeviceByEntity(entityId) {
  return entityId === 'light.a' ? { entity_id: 'light.a', name: '吸顶灯' } : null;
}
function ensureHaDetailSheet() {}
function renderHaDetail() {}
const bodyClasses = [];
const document = {
  activeElement: null,
  body: { classList: { add(c) { bodyClasses.push('+' + c); },
                       remove(c) { bodyClasses.push('-' + c); } } },
  getElementById(id) {
    if (id === 'haDetailRoot') return { className: 'sheet-root' };
    if (id === 'haDeviceGrid') return grid;
    return null;
  },
  querySelector() { return { focus() {} }; }
};
let cards = [];
const grid = { querySelectorAll(sel) { return sel === '.ha-device' ? cards : []; } };
""" + _extract("_haFindCardByEntity") + "\n" + _extract("openHaDetail") + "\n" + \
        _extract("closeHaDetail") + r"""
let bad = 0;
function want(c, m) { if (!c) { console.log('FAIL ' + m); bad++; } }
const oldCard = mkCard('light.a');
cards = [oldCard];
document.activeElement = { tagName: 'BODY' };
openHaDetail('light.a');
want(_haDetailId === 'light.a', '详情没标为打开');
want(_haDetailOpener === oldCard, 'opener 没记住打开它的卡（activeElement=body 时应按 entity 找）');
// 模拟轮询把这张卡整片/单卡换掉：旧引用 isConnected=false，新卡在网格里
oldCard.isConnected = false;
const newCard = mkCard('light.a');
cards = [newCard];
closeHaDetail();
want(_haDetailId === null, '详情没关闭');
want(_haDetailOpener === null, 'opener 引用没清掉');
want(newCard.focused === true, '关闭详情后焦点没还给按 entity 找回的新卡');
want(focusLog.join(',') === 'light.a', 'focus 调用次数/对象不对: ' + focusLog.join(','));
if (bad) { console.log('W10 opener 焦点真跑不符: ' + bad + ' 处'); process.exit(1); }
console.log('OK');
"""
    _run_node(harness)


# ════════════════════════════════════════════════════════════════════
# 静态钉：焦点保持 / aria-labelledby
# ════════════════════════════════════════════════════════════════════
def test_detail_render_preserves_focus_and_has_accessible_name():
    render = _extract("renderHaDetail")
    assert "panel.contains(activeBefore)" in render
    assert "_haFocusSig(activeBefore)" in render
    assert "_haApplyFocusSig(panel, focusSig)" in render
    assert "_haCaptureGridFocus(grid)" in JS
    assert "_haRestoreGridFocus(grid, focusDesc)" in JS
    assert "_haReplaceChangedCards(grid, devices)" in JS
    assert "layoutSig !== HA_STATE.layoutSig" in JS
    assert "sceneSig !== HA_STATE.sceneSig" in JS
    for token in (
        'aria-labelledby="haDetailTitle"',
        'id="haDetailTitle"',
        'aria-labelledby="gwSheetTitle"',
        'id="gwSheetTitle"',
        'aria-labelledby="devSettingsTitle"',
        'id="devSettingsTitle"',
    ):
        assert token in JS, "dialog 缺可访问名称锚点: " + token


def test_dead_scene_group_toggle_removed():
    for token in ("_haSensorOpen", "toggleHaSensorGroup", "data-ha-sensor-toggle"):
        assert token not in JS, "传感器折叠死代码还在: " + token
