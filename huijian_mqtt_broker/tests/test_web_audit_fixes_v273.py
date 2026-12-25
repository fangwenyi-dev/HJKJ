# -*- coding: utf-8 -*-
"""v2.7.3：全量 Web 审计确认缺陷的回归（主页面 + 页头入口 + 平台页签）。

这些用例优先用 node 抽取生产函数真跑，避免再出现"只改文案没改行为"。
Apple Home 的专项回归在 test_apple_home_fixes_v273.py。
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WWW = ROOT / "www"
JS = (WWW / "js" / "huijian.js").read_text(encoding="utf-8")
HUAWEI = (WWW / "js" / "huawei-life.js").read_text(encoding="utf-8")
TUYA = (WWW / "js" / "tuya-life.js").read_text(encoding="utf-8")
HTML = (WWW / "index.html").read_text(encoding="utf-8")


def _node():
    node = os.environ.get("NODE_BIN") or shutil.which("node") or shutil.which("node.exe")
    assert node, "node 不可用"
    return node


def _extract(name: str, src: str = JS) -> str:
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


def _run_node(script: str):
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "probe.js"
        p.write_text(script, encoding="utf-8")
        r = subprocess.run(
            [_node(), str(p)], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=60,
        )
    assert r.returncode == 0 and "OK" in (r.stdout or ""), (
        f"node 真跑失败\nSTDOUT:\n{r.stdout}\nSTDERR:\n{r.stderr}"
    )
    return r.stdout


def test_header_update_button_switches_to_visible_update_panel():
    check = _extract("checkForUpdates")
    script = r"""
const calls = [];
const card = { style: {}, scrollIntoView() { calls.push('scroll'); } };
const content = { innerHTML: '' };
const document = {
  getElementById(id) { return id === 'updateCard' ? card : (id === 'updateContent' ? content : null); }
};
const window = { HuaweiLife: { switchTab(tab) { calls.push('tab:' + tab); } } };
let CURRENT_VERSION = '2.7.2';
function fetchLatestRelease() { return Promise.resolve({ latestVersion: '2.7.2', latestRelease: { body: '' } }); }
function renderUpdateBadge(v) { calls.push('badge:' + v); }
function compareVersions() { return 0; }
function escapeHtml(s) { return String(s); }
function safeReleaseUrl(s) { return s; }
function showToast() {}
""" + check + r"""
(async () => {
  await checkForUpdates();
  await new Promise(r => setTimeout(r, 20));
  if (calls[0] !== 'tab:weapp') throw new Error('没有先切到可见更新页签: ' + calls.join(','));
  if (!calls.includes('scroll')) throw new Error('没有把更新卡滚入视口');
  if (card.style.display !== 'block') throw new Error('更新卡没显示');
  console.log('OK');
})();
"""
    _run_node(script)


def test_header_refresh_dispatches_to_active_platform_tab():
    fn = _extract("refreshActiveTab")
    script = r"""
const calls = [];
const cases = [
  ['tab-huawei', 'huawei'], ['tab-tuya', 'tuya'], ['tab-apple', 'apple']
];
function makeWindow(name) {
  const out = {};
  out[name + 'Life'] = { refresh() { calls.push(name); } };
  return out;
}
let active = '';
global.window = {};
global.document = { body: { classList: { contains(c) { return c === active; } } } };
function refreshAll(manual) { calls.push('home:' + manual); }
""" + fn + r"""
for (const [cls, name] of cases) {
  active = cls;
  global.window = name === 'huawei' ? { HuaweiLife: { refresh() { calls.push('huawei'); } } }
    : name === 'tuya' ? { TuyaLife: { refresh() { calls.push('tuya'); } } }
    : { AppleHome: { refresh() { calls.push('apple'); } } };
  refreshActiveTab();
}
active = '';
refreshActiveTab();
if (calls.join(',') !== 'huawei,tuya,apple,home:true') {
  throw new Error('分派错误: ' + calls.join(','));
}
console.log('OK');
"""
    _run_node(script)


def test_offline_cover_never_claims_open_or_closed():
    fn = _extract("haTileCard")
    script = r"""
const HA_POWER_SVG = '<svg/>';
const HA_TOGGLE_SVG = '<svg/>';
function escapeHtml(s) { return String(s == null ? '' : s); }
function haIconSvg() { return '<svg/>'; }
function haSearchText(d) { return d.name + ' ' + d.entity_id; }
""" + fn + r"""
const offline = haTileCard({
  domain: 'cover', entity_id: 'cover.demo', name: '窗', online: false, on: false,
  position: 50, room: '客厅',
});
if (!offline.includes('不可用')) throw new Error('离线 cover 没显示不可用: ' + offline);
if (offline.includes('已开 50%') || offline.includes('>已关<')) throw new Error('离线 cover 仍显示开合状态');
if (!offline.includes('is-unavailable')) throw new Error('离线样式丢了');
const online = haTileCard({
  domain: 'cover', entity_id: 'cover.demo', name: '窗', online: true, on: true,
  position: 50, room: '客厅',
});
if (!online.includes('已开 50%')) throw new Error('在线 cover 开度被误改');
console.log('OK');
"""
    _run_node(script)


def test_failed_position_rollback_can_ignore_active_slider():
    fn = _extract("userInteracting")
    script = r"""
const USER_INPUT_AT = new WeakMap();
const USER_INPUT_HOLD_MS = 4000;
const slider = {};
const document = { activeElement: slider };
""" + fn + r"""
if (userInteracting(slider) !== true) throw new Error('正常轮询应保留交互保护');
if (userInteracting(slider, true) !== false) throw new Error('失败回滚 force 仍被焦点拦住');
console.log('OK');
"""
    _run_node(script)
    assert "updateGatewayDevices(entryId,\n                    (typeof GATEWAY_SN_BY_ENTRY !== 'undefined' && GATEWAY_SN_BY_ENTRY[entryId]) || '',\n                    true);" in JS
    assert "if (_deviceRefreshInFlight[entryId] && force !== true) return _deviceRefreshInFlight[entryId];" in JS


def test_failed_ha_action_invalidates_optimistic_card_cache():
    fn = _extract("_haInvalidateCachedEntity")
    run = _extract("haRunAction")
    script = r"""
const toasts = [];
function showToast(msg, type) { toasts.push({msg, type}); }
const HA_STATE = {
  devices: [{ entity_id: 'media.demo', domain: 'media_player' }],
  cards: { 'media.demo': '{"muted":false}' },
  sig: 'old-sig',
};
function haCardKey(d) { return d.entity_id; }
function haActionScope() { return { getAttribute(k) { return k === 'data-ha-entity' ? 'media.demo' : null; } }; }
let _haForceNextRefresh = false;
let _haForceTarget = null;
let loads = 0;
function loadHaDevices() { loads += 1; }
""" + fn + "\n" + run + r"""
const button = { disabled: false, isConnected: true };
haRunAction(button, () => Promise.reject(new Error('service rejected')), '不应显示');
setTimeout(() => {
  if (HA_STATE.sig !== '') throw new Error('失败后签名没作废，刷新会早退');
  if (Object.prototype.hasOwnProperty.call(HA_STATE.cards, 'media.demo')) {
    throw new Error('失败后卡片缓存没作废，乐观状态不会回滚');
  }
  if (toasts.length !== 1 || toasts[0].type !== 'err') throw new Error('失败 toast 丢了');
  if (loads !== 0 && button.disabled) throw new Error('按钮状态未收口');
  console.log('OK');
}, 30);
"""
    _run_node(script)


def test_restart_reminder_comes_from_server_status_not_browser_storage():
    """安装/同步后的待重启提示来自助手 data_dir 持久化状态。

    Tuya 页有硬性安全契约：JS 源码里不允许出现 localStorage/sessionStorage；
    刷新后的提示必须由 status.bridge.restart_pending 提供，清除走
    /bridge/restart-ack（由后端测试验证落盘/清除）。
    """
    for src in (HUAWEI, TUYA):
        assert "restart_pending" in src
        assert "restart-ack" in src
        assert "clear-restart" in src
    assert "localStorage" not in TUYA
    assert "sessionStorage" not in TUYA
    assert "function restartNoticeText(pending)" in HUAWEI
    assert "function restartNoticeText(pending)" in TUYA


def test_tuya_already_configured_setup_wizard_hides_dead_add_button():
    fn = _extract("openAddIntegration", TUYA)
    assert "虚拟网关已创建，无需重复添加" in fn
    assert "S.status.bridge.entries" in fn


def test_ws_reserved_ports_include_three_platform_helpers():
    import sys
    sys.path.insert(0, str(ROOT / "custom_components" / "window_controller_gateway"))
    try:
        from const import WS_RESERVED_PORTS
    finally:
        sys.path.pop(0)
    assert {10999, 11000, 11001}.issubset(set(WS_RESERVED_PORTS))


def test_tuya_proxy_timeout_longer_than_backend_and_frontend():
    run_sh = (ROOT / "run.sh").read_text(encoding="utf-8")
    ingress = (ROOT / "ingress.conf").read_text(encoding="utf-8")
    assert "proxy_read_timeout 150s;" in run_sh
    assert "proxy_read_timeout 150s;" in ingress
