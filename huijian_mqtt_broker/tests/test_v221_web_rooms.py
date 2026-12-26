"""v2.2.1：Web 端房间化（HA 区域 → /devices.room → 房间栏）。

覆盖：
- 加载项 `/devices` 随设备返回 room（空串＝未分房/取不到）；
- 页面结构与脚本：网关瓦片、房间栏、房间过滤、搜索/在线筛选；
- 不破坏既有设备卡/设置抽屉/URL 入口契约的结构面。
"""
import os
import re
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
from pathlib import Path

import pytest

from custom_components.window_controller_gateway import api as api_mod

ROOT = Path(__file__).resolve().parents[1]
INDEX = (ROOT / "www" / "index.html").read_text(encoding="utf-8")
JS = (ROOT / "www" / "js" / "huijian.js").read_text(encoding="utf-8")
CSS = (ROOT / "www" / "css" / "huijian.css").read_text(encoding="utf-8")


class _AreaReg:
    def __init__(self, areas):
        self.areas = dict(areas)

    def async_get_area(self, area_id):
        return self.areas.get(area_id)


class _DeviceReg:
    def __init__(self, devices):
        self.devices = list(devices)


class _EntityReg:
    def __init__(self):
        self.entities = {}


@pytest.mark.asyncio
async def test_devices_view_exposes_room_from_ha_area(monkeypatch):
    gw = SimpleNamespace(
        id="gw-1", name="1 号网关", name_by_user=None, via_device_id=None,
        identifiers=[("window_controller_gateway", "GW-SN")],
        config_entry_id="cfg-1", area_id=None,
    )
    child = SimpleNamespace(
        id="dev-1", name="推拉门", name_by_user=None, via_device_id="gw-1",
        identifiers=[("window_controller_gateway", "500500000001")],
        config_entry_id="cfg-1", area_id="area_living",
    )
    hass = SimpleNamespace(
        data={},
        states=SimpleNamespace(get=lambda entity_id: None),
    )
    monkeypatch.setattr(api_mod.dr, "async_get", lambda _hass: _DeviceReg([gw, child]))
    monkeypatch.setattr(api_mod.er, "async_get", lambda _hass: _EntityReg())
    monkeypatch.setattr(api_mod, "_room_registry",
                        lambda _hass: _AreaReg({"area_living": SimpleNamespace(name="客厅")}))

    view = api_mod.WindowGatewayDevicesView()
    view.json = lambda data: data  # type: ignore[method-assign]
    request = SimpleNamespace(app={"hass": hass}, query={"config_entry_id": "cfg-1"})
    result = await view.get(request)

    by_id = {d["id"]: d for d in result}
    assert by_id["dev-1"]["room"] == "客厅"
    assert by_id["dev-1"]["area_id"] == "area_living"
    assert by_id["gw-1"]["room"] == ""
    assert by_id["gw-1"]["area_id"] == ""


def test_missing_area_registry_degrades_to_empty_room():
    assert api_mod._room_name_from_registry(None, "area_living") == ""
    assert api_mod._room_name_from_registry(_AreaReg({}), "gone") == ""
    assert api_mod._room_name_from_registry(
        _AreaReg({"area_living": SimpleNamespace(name="  客厅  ")}), "area_living") == "客厅"


# ==================== 2. 房间化页面结构与脚本锚 ====================

def test_room_ui_anchors_exist():
    for token in ('id="roomBar"', 'id="roomTabs"', 'id="roomDeviceGrid"',
                  'id="roomSearchInput"', 'id="roomFilter"', 'id="overviewCounts"'):
        assert token in INDEX, "缺少 Web 房间化锚点 %s" % token
    assert INDEX.index('id="statusCard"') < INDEX.index('id="roomBar"') \
        < INDEX.index('id="roomDeviceGrid"'), \
        "概览 → 房间栏 → 设备网格的顺序被改乱"
    assert 'class="card card-flush" id="roomSection"' in INDEX


def test_gateway_tiles_and_room_display_wiring():
    # 网关瓦片：点击进入操作面板；配对/状态不在瓦片内直接暴露按钮，而是由
    # 操作面板承接（保持原功能可达）。
    for token in ("openGatewaySheet(", "openGatewayPicker()",
                  "if (entry.disabled_by || (entry.state && entry.state !== 'loaded'))",
                  "id=\"devices-", "roomGrid.innerHTML = roomHtml"):
        assert token in JS, "Web 房间化接线缺失: %s" % token
    assert 'id="devices-' not in JS[JS.index("function renderGateway"):JS.index("function renderGatewayDisabled")], \
        "renderGateway 不应再把设备容器嵌套在网关瓦片里"
    # 设备卡带 data-room + 房间标签；状态刷新会比对房间变化
    assert 'data-room="' in JS and "renderDevice" in JS
    assert "serverRooms" in JS and "renderedRooms" in JS


def test_room_filter_behavior_with_fake_dom():
    """真跑 syncRoomUI：房间切换/在线筛选/搜索只切换 card.hidden。"""
    node = os.environ.get("NODE_BIN") or shutil.which("node") or shutil.which("node.exe")
    assert node, "node 不可用，无法真跑房间筛选"

    def extract(name):
        pat = re.compile(r"(?:async\s+)?function\s+" + re.escape(name) + r"\s*\(")
        hits = [m.start() for m in pat.finditer(JS)]
        assert len(hits) == 1, "函数 %s 出现 %d 次" % (name, len(hits))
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

    harness = r"""
const ROOM_STATE = { current: 'all', search: '', onlyOnline: false };
let ROOM_TAB_SIG = '';
function setTextIfChanged(el, text) { if (el) el.textContent = text; }
function escapeHtml(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g,
    c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]);
}
function card(room, name, sn, online) {
  const dot = { classList: { contains: c => c === 'dot-online' && online } };
  return {
    hidden: false,
    getAttribute(k) { return k === 'data-room' ? room : null; },
    querySelector(sel) {
      if (sel === '.dev-dot') return dot;
      if (sel === '.dev-name-text') return { textContent: name };
      if (sel === '.device-sn') return { textContent: 'SN: ' + sn };
      return null;
    }
  };
}
const cards = [
  card('客厅', '推拉门', 'A1', true),
  card('客厅', '落地窗', 'A2', false),
  card('主卧', '北窗', 'B1', true),
  card('', '高窗', 'C1', true)
];
function scene(room, name) {
  return {
    hidden: false,
    getAttribute(k) { return k === 'data-room' ? room : null; },
    querySelector() { return null; },
  };
}
const sceneCards = [
  scene('客厅', '观影'),
  scene('书房', '阅读'),
  scene('', '打开'),
  scene('', '关闭')
];
const sceneRow = {
  querySelectorAll(sel) { return sel === '.scene-card' ? sceneCards : []; }
};
const sceneBar = { hidden: false };
const sceneCount = { textContent: '' };
const attrs = {};
const grid = {
  querySelectorAll(sel) { return sel === '.device-item' ? cards : []; },
  setAttribute(k, v) { attrs[k] = v; }
};
grid.attrs = attrs;
let tabHtml = '';
let tabs = [];
const tabsEl = {
  get innerHTML() { return tabHtml; },
  set innerHTML(v) {
    tabHtml = String(v);
    tabs = Array.from(tabHtml.matchAll(/data-room="([^"]*)"/g), m => ({
      key: m[1], active: false,
      getAttribute(k) { return k === 'data-room' ? this.key : null; },
      classList: { toggle(cls, on) { if (cls === 'active') this.active = !!on; } }
    }));
  },
  querySelectorAll(sel) { return sel === '.room-tab' ? tabs : []; }
};
const roomBar = { hidden: false };
const roomTitle = { textContent: '' };
const roomSub = { textContent: '' };
const overviewCounts = { textContent: '' };
const roomEmpty = { hidden: false };
const roomEmptyTitle = { textContent: '' };
const roomEmptyDesc = { textContent: '' };
const roomFilter = { querySelectorAll() { return []; } };
const document = {
  getElementById(id) {
    return ({
      roomDeviceGrid: grid, roomTabs: tabsEl, roomBar,
      roomTitle, roomSub, overviewCounts, roomEmpty, roomEmptyTitle,
      roomEmptyDesc, roomFilter, sceneRow, sceneBar, sceneCount
    })[id] || null;
  },
  querySelectorAll() { return []; }
};
    """ + extract("_roomOfCard") + "\n" + extract("_cardIsOnline") + "\n" + \
        extract("_roomTabHtml") + "\n" + extract("syncRoomUI") + r"""
let bad = 0;
function want(c, m) { if (!c) { console.log('FAIL ' + m); bad++; } }
syncRoomUI();
want(roomBar.hidden === false, '有房间数据时应显示房间栏');
want(grid.attrs['data-room-mode'] === 'on', '房间模式应开启');
want(tabs.map(t => t.key).join(',') === 'all,客厅,主卧,书房,__unassigned__',
     '房间 tab 顺序/未分配错误: ' + tabs.map(t => t.key).join(','));
want(cards.every(c => c.hidden === false), '全屋初始应显示全部设备');
want(sceneCards.every(c => c.hidden === false) && sceneBar.hidden === false &&
     sceneCount.textContent === '4', '全屋应显示全部场景/全局快捷按钮');
want(tabs.map(t => t.key).includes('书房'), '只有场景的房间也应出现在房间栏');
ROOM_STATE.current = '客厅';
syncRoomUI();
want(roomTitle.textContent === '客厅', '切房间标题没变: ' + roomTitle.textContent);
want(grid.attrs['data-room-view'] === 'room', '房间模式标记没设');
want(cards[0].hidden === false && cards[1].hidden === false &&
     cards[2].hidden === true && cards[3].hidden === true,
     '客厅只应显示客厅两张卡');
want(sceneCards[0].hidden === false && sceneCards[1].hidden === true &&
     sceneCards[2].hidden === true && sceneCards[3].hidden === true &&
     sceneBar.hidden === false &&
     sceneCount.textContent === '1', '客厅只应显示客厅场景，隐藏全屋快捷按钮');
ROOM_STATE.onlyOnline = true;
syncRoomUI();
want(cards[0].hidden === false && cards[1].hidden === true,
     '只看在线应隐藏离线卡');
ROOM_STATE.onlyOnline = false;
ROOM_STATE.search = '落地';
syncRoomUI();
want(cards[0].hidden === true && cards[1].hidden === false,
     '搜索应按设备名过滤');
ROOM_STATE.search = '';
ROOM_STATE.current = 'all';
syncRoomUI();
want(cards.every(c => c.hidden === false), '搜索/筛选清空后全屋应全部可见');
want(sceneCards.every(c => c.hidden === false), '回到全屋应恢复全部场景/快捷');
ROOM_STATE.current = '主卧';
syncRoomUI();
want(sceneCards.every(c => c.hidden === true) && sceneBar.hidden === true &&
     sceneCount.textContent === '0', '没有场景的房间应隐藏场景栏');
if (bad) { console.log('syncRoomUI 真跑不符: ' + bad + ' 处'); process.exit(1); }
console.log('OK');
"""
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "room_ui.js"
        p.write_text(harness, encoding="utf-8")
        r = subprocess.run([node, str(p)], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=60)
    assert r.returncode == 0 and "OK" in (r.stdout or ""), \
        "syncRoomUI 真跑失败：\n%s\n%s" % (r.stdout, r.stderr)


def test_room_css_has_grid_and_tab_rules():
    assert "#roomDeviceGrid" in CSS, "房间网格 id 样式缺位"
    # v2.7.4：右栏迁出后主区铺满，4 列写死会让卡片过大；改为按容器宽度自适应。
    assert "repeat(auto-fill, minmax(min(250px, 100%), 1fr))" in CSS
    assert "repeat(4, minmax(0, 1fr))" not in CSS
    assert ".room-tab.active" in CSS and ".room-chip" in CSS
    assert ".room-grid > .device-list" in CSS and "display: contents" in CSS


def test_gateway_tile_markup_closes_every_div():
    """网关瓦片改版必须自带完整闭合——缺一个 </div> 会把后两台网关吞成
    第一台的子节点（本地 1600 实测第一张卡撑满整行 1472px）。"""
    import re as _re

    def extract(name):
        pat = _re.compile(r"(?:async\s+)?function\s+" + _re.escape(name) + r"\s*\(")
        i = [m.start() for m in pat.finditer(JS)]
        assert len(i) == 1, name
        s = i[0]
        j = JS.index("{", s)
        depth = 0
        for k in range(j, len(JS)):
            if JS[k] == "{":
                depth += 1
            elif JS[k] == "}":
                depth -= 1
                if depth == 0:
                    return JS[s:k + 1]
        raise AssertionError(name)

    for fn in ("renderGateway", "renderGatewayDisabled"):
        body = extract(fn)
        assert body.count("<div") == body.count("</div>"), \
            "%s 的 <div> 开闭不平衡（会破坏网关容器结构）" % fn


def test_gateway_overview_stays_compact():
    """顶部概览的高度收口不能回退到 2.2.1 的 88px 瓦片/250px 卡片。"""
    css = CSS.replace("\r\n", "\n")
    assert "#statusCard { padding: 12px 16px 12px;" in css
    assert "#statusCard .status-grid { margin-bottom: 9px;" in css
    assert "#gatewayContainer .gw-meta {" in css
    assert "grid-template-columns: max-content max-content;" in css
    assert "#gatewayContainer .gateway-item > .gateway-header {\n    min-height: 58px;" in css
    assert ".gw-add { min-height: 58px; }" in css
