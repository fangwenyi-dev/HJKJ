"""Web 面板 2026-12-19 审计 P0/P1 修复（W1–W11）。

覆盖（对应 www/js/huijian.js 的修改）：
- W1 房间搜索：卡片根 data-ha-search 优先，旧卡回退 .dev-name-text / .device-sn；
- W2 媒体音源：select[data-ha-media-source] 只在 haHandleChange 里按新值下发；
- W3 haMediaRow 带 data-ha-muted，静音状态能真正来回切换；
- W4 媒体详情 patch 补齐静音/音量/随机/循环/音源/专辑/封面 + 面板状态位；
- W5 场景栏 script 卡发 script.turn_on（button/scene 语义不变）；
- W6 媒体行按 can_prev / can_next / can_mute 门控；
- W7 状态位（data-ha-shuffle-on / data-ha-repeat-mode）与控件位分名；
- W8 keypad 只读标签（不再渲染成可点按钮）；
- W9 refreshAll 与 silentRefresh 共用 _refreshRoundBusy 在飞锁；
- W11 tile / media / sensor 卡补 tabindex 键盘可达。

本文件同时含**真跑**测试：用 node + 假 DOM 抽取生产函数执行（不是源码子串断言）。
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
    """按大括号配平抽出唯一一个 `function name(` 的定义（含 async）。"""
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
# W1 房间搜索
# ════════════════════════════════════════════════════════════════════
def test_every_card_renderer_sets_search_attr():
    for fn in ("renderDevice", "haTileCard", "haMediaRow", "haSensorChip", "haDeviceCard"):
        body = _extract(fn)
        assert "data-ha-search=" in body, "%s 没给卡片根挂 data-ha-search（W1）" % fn
    assert "function haSearchText(d)" in JS
    assert "escapeHtml(haSearchText(d))" in JS


def test_sync_room_ui_prefers_search_attr_and_keeps_fallback():
    body = _extract("syncRoomUI")
    assert "card.getAttribute('data-ha-search')" in body, "搜索没读 data-ha-search"
    assert "const nameEl = card.querySelector('.dev-name-text');" in body, \
        "旧卡回退 .dev-name-text 被删"
    assert "const snEl = card.querySelector('.device-sn');" in body, \
        "旧卡回退 .device-sn 被删"
    assert body.index("data-ha-search") < body.index("nameEl = card.querySelector"), \
        "应先读 data-ha-search 再回退"


def test_search_works_for_tile_media_sensor_cards_in_node():
    """真跑 syncRoomUI：没有 .dev-name-text 的新卡型（tile/media/sensor）必须能按名搜。

    旧实现只读 .dev-name-text / .device-sn ⇒ 媒体与传感器 haystack 为空，
    输入任意字符都被隐藏；灯/窗帘/风扇只能按类型字搜。"""
    harness = r"""
const ROOM_STATE = { current: 'all', search: '', onlyOnline: false, scope: 'all' };
let ROOM_TAB_SIG = '';
function setTextIfChanged(el, text) { if (el) el.textContent = text; }
function escapeHtml(s) { return String(s == null ? '' : s); }
function mkCard(room, search, name, online) {
  const dot = { classList: { contains: c => c === 'dot-online' && online } };
  const attrs = { 'data-room': room };
  if (search !== null) attrs['data-ha-search'] = search;
  return {
    hidden: false,
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null; },
    querySelector(sel) {
      if (sel === '.dev-dot') return dot;
      if (sel === '.dev-name-text') return name === null ? null : { textContent: name };
      if (sel === '.device-sn') return null;
      return null;
    }
  };
}
// 新卡型：只有 data-ha-search（名称 + 类型 + 实体 id），没有 .dev-name-text
const tile = mkCard('客厅', '吸顶灯 灯 light.ceiling', null, true);
const media = mkCard('客厅', '客厅音箱 媒体 media_box', null, true);
const sensor = mkCard('主卧', '温湿度传感器 传感器 sensor.temp', null, true);
// 旧卡：没有 data-ha-search，只能回退 .dev-name-text
const legacy = mkCard('主卧', null, '老卡片', true);
const cards = [tile, media, sensor, legacy];
function emptyEl() { return { textContent: '', hidden: false }; }
const els = {
  roomTitle: emptyEl(), roomSub: emptyEl(), overviewCounts: emptyEl(),
  roomEmpty: emptyEl(), roomEmptyTitle: emptyEl(), roomEmptyDesc: emptyEl(),
  sceneBar: emptyEl(), sceneCount: emptyEl(),
  openerGroupLabel: emptyEl(), openerCount: emptyEl(),
  haGroupLabel: emptyEl(), haCount: emptyEl(),
  roomBar: emptyEl(), roomTabs: { innerHTML: '', querySelectorAll() { return []; } },
  roomFilter: { querySelectorAll() { return []; } },
  roomScope: { querySelectorAll() { return []; } },
  sceneRow: { querySelectorAll() { return []; } }
};
const attrs = {};
const grid = {
  querySelectorAll(sel) { return sel === '.device-item' ? cards : []; },
  setAttribute(k, v) { attrs[k] = v; }
};
const document = {
  getElementById(id) { return id === 'roomDeviceGrid' ? grid : (els[id] || null); },
  querySelectorAll() { return []; }
};
""" + _extract("_roomOfCard") + "\n" + _extract("_cardIsOnline") + "\n" + \
        _extract("_roomTabHtml") + "\n" + _extract("syncRoomUI") + r"""
let bad = 0;
function want(c, m) { if (!c) { console.log('FAIL ' + m); bad++; } }
function hiddenFor(q) { ROOM_STATE.search = q; syncRoomUI(); return cards.map(c => c.hidden); }
let h = hiddenFor('吸顶灯');
want(h[0] === false, '灯卡按名称搜不到（data-ha-search 没生效）: ' + JSON.stringify(h));
h = hiddenFor('media_box');
want(h[1] === false, '媒体卡按实体 id 搜不到: ' + JSON.stringify(h));
h = hiddenFor('温湿度');
want(h[2] === false, '传感器卡按名称搜不到: ' + JSON.stringify(h));
h = hiddenFor('老卡');
want(h[3] === false, '旧卡回退 .dev-name-text 失败: ' + JSON.stringify(h));
h = hiddenFor('灯');
want(h[0] === false && h[1] === true && h[2] === true && h[3] === true,
     '类型字搜索串错了: ' + JSON.stringify(h));
ROOM_STATE.search = '';
syncRoomUI();
want(cards.every(c => c.hidden === false), '清空搜索后应全部可见');
if (bad) { console.log('W1 搜索真跑不符: ' + bad + ' 处'); process.exit(1); }
console.log('OK');
"""
    _run_node(harness)


# ════════════════════════════════════════════════════════════════════
# W2 媒体音源走 change
# ════════════════════════════════════════════════════════════════════
def test_media_source_is_claimed_by_change_not_click():
    click_sel = JS[JS.index("function haHandleAction(event) {"):]
    click_sel = click_sel[:click_sel.index("if (!target) return;")]
    assert "[data-ha-media-source]" not in click_sel, \
        "点击选择器仍含 media-source：展开下拉时会读旧值发错（W2）"
    act = _extract("haHandleAction")
    assert "target.hasAttribute('data-ha-media-source')" not in act, \
        "haHandleAction 仍有 media-source 分支（应移到 change）"
    chg = _extract("haHandleChange")
    assert "select[data-ha-media-source]" in chg, "change 里没有 media-source 分支"
    block = chg[chg.index("select[data-ha-media-source]"):]
    assert "select_source" in block[:600], "change 分支没发 select_source"
    assert "source: pickedSource" in block[:600], "change 分支没按新选值下发"


def test_media_source_change_sends_new_value_in_node():
    harness = r"""
const calls = [];
const done = [];
function haActionScope() {
  return { getAttribute(k) { return k === 'data-ha-entity' ? 'media_player.living' : null; } };
}
function haCallService(domain, service, data) {
  calls.push({ domain, service, data }); return Promise.resolve(true);
}
function haRunAction(button, task, okText) {
  return Promise.resolve().then(task).then(function () { done.push(okText); });
}
""" + _extract("haHandleChange") + r"""
(async function () {
  const select = {
    value: 'Spotify',
    matches(sel) { return sel === 'select[data-ha-media-source]'; }
  };
  haHandleChange({ target: select });
  await new Promise(r => setTimeout(r, 20));
  if (calls.length !== 1) { console.log('应发 1 次 select_source，实际 ' + calls.length); process.exit(1); }
  const c = calls[0];
  if (c.domain !== 'media_player' || c.service !== 'select_source' ||
      c.data.entity_id !== 'media_player.living' || c.data.source !== 'Spotify') {
    console.log('select_source 实参不对: ' + JSON.stringify(c)); process.exit(1);
  }
  console.log('OK');
})();
"""
    _run_node(harness)


# ════════════════════════════════════════════════════════════════════
# W3 / W6 媒体行状态与能力门控
# ════════════════════════════════════════════════════════════════════
def test_media_row_carries_muted_and_capability_gates():
    row = _extract("haMediaRow")
    assert "' data-ha-muted=\"' + (d.muted ? '1' : '0') + '\"'" in row, \
        "haMediaRow 没带 data-ha-muted（静音切换永远读到 false）"
    assert "online && d.can_prev !== false" in row, "上一曲没按 can_prev 门控"
    assert "online && d.can_next !== false" in row, "下一曲没按 can_next 门控"
    assert "online && d.can_mute !== false" in row, "静音钮没按 can_mute 门控"


def test_media_row_render_gates_buttons_in_node():
    harness = r"""
const HA_PREV_SVG = 'PREV', HA_NEXT_SVG = 'NEXT', HA_PLAY_SVG = 'PLAY', HA_PAUSE_SVG = 'PAUSE';
const HA_VOL_SVG = 'VOL', HA_MUTE_SVG = 'MUTE';
function haIconSvg() { return '<svg></svg>'; }
function haClock() { return '0:00'; }
""" + _extract("escapeHtml") + "\n" + _extract("haSearchText") + "\n" + _extract("haMediaRow") + r"""
const html = haMediaRow({
  name: '客厅音箱', type_label: '媒体', entity_id: 'media_player.live', room: '客厅',
  online: true, playing: false, duration: 0, position: 0, volume: 30, muted: false,
  shuffle: false, repeat: 'off', can_prev: false, can_next: true, can_mute: false
});
let bad = 0;
function want(c, m) { if (!c) { console.log('FAIL ' + m); bad++; } }
want(html.indexOf('data-ha-media-prev="1" disabled>') >= 0, 'can_prev=false 时上一曲仍可点');
want(html.indexOf('data-ha-media-next="1">') >= 0, 'can_next=true 时下一曲被禁用');
want(html.indexOf('data-ha-media-mute="1" disabled>') >= 0, 'can_mute=false 时静音仍可点');
want(html.indexOf('data-ha-muted="0"') >= 0, '根节点没有 data-ha-muted');
want(html.indexOf('data-ha-shuffle-on="0"') >= 0, '根节点没有 data-ha-shuffle-on');
want(html.indexOf('data-ha-repeat-mode="off"') >= 0, '根节点没有 data-ha-repeat-mode');
want(html.indexOf('data-ha-search="客厅音箱 媒体 media_player.live"') >= 0, '没有 data-ha-search');
want(html.indexOf('tabindex="0"') >= 0, '媒体行没有 tabindex（键盘不可达）');
if (bad) { console.log('W3/W6 媒体行真跑不符: ' + bad + ' 处'); process.exit(1); }
console.log('OK');
"""
    _run_node(harness)


# ════════════════════════════════════════════════════════════════════
# W5 script 卡 / W7 预设去重 / W8 keypad
# ════════════════════════════════════════════════════════════════════
def test_scene_script_kind_uses_script_turn_on():
    body = _extract("bindHaControls")
    seg = body[body.index("sceneRow.addEventListener"):]
    assert "kind === 'script'" in seg, "场景栏没有 script 分支"
    assert "domain = 'script'" in seg and "service = 'turn_on'" in seg, \
        "script 卡没走 script.turn_on"
    assert "domain = 'input_button'" in seg and "service = 'press'" in seg, \
        "button 快捷卡语义被改坏"
    assert "var domain = 'scene';" in seg and "var service = 'turn_on';" in seg, \
        "scene 默认语义被改坏"


def test_climate_presets_render_once():
    body = _extract("_haDetailClimate")
    assert body.count(">预设<") == 1, "空调详情仍渲染了多段「预设」（W7 去重失败）"
    assert body.count("detailPresets") >= 2 and "const presets = d.preset_modes" not in body, \
        "第二段重复的 presets 变量/渲染块还在"


def test_keypad_keys_are_not_buttons():
    card = _extract("haDeviceCard")
    assert '<span class="keypad-key">' in card, "keypad 按键仍是可点按钮（W8）"
    assert '<button class="keypad-key"' not in card, "keypad 仍渲染 <button class=keypad-key>"


# ════════════════════════════════════════════════════════════════════
# W4 媒体详情 patch 完整性
# ════════════════════════════════════════════════════════════════════
def test_media_patch_covers_all_mutable_state():
    body = _extract("_haDetailPatchMedia")
    for token in (
        "panel.setAttribute('data-ha-muted'",
        "panel.setAttribute('data-ha-shuffle-on'",
        "panel.setAttribute('data-ha-repeat-mode'",
        "panel.setAttribute('data-ha-on'",
        "aria-pressed",
        "media-vol-num",
        "media-btn-txt",
        "select[data-ha-media-source]",
        "media-art img",
        "ha-detail-album",
        "hero.disabled",
        "mute.disabled",
        "userInteracting(seek)",
        "userInteracting(volInput)",
        "_haMediaStructSig(d)",
    ):
        assert token in body, "媒体详情 patch 缺字段/状态同步: " + token
    assert "if (!userInteracting(seek))" in body, "进度条拖动保护不是 userInteracting（iOS 不设 activeElement）"
    sig = _extract("_haMediaStructSig")
    for token in ("'seek'", "'prev'", "'next'", "'vol'", "'repeat'", "'shuffle'",
                  "d.can_source", "sources.join", "'art'", "'album'"):
        assert token in sig, "结构签名缺控件: " + token
    assert "panel._haMediaStruct = _haMediaStructSig(d)" in JS, "renderHaDetail 没记结构签名"


def test_media_patch_updates_all_state_in_node():
    """真跑 _haDetailPatchMedia：从 stop/未静音/随机关/循环关 → playing/静音/随机开/循环列表。"""
    harness = r"""
const HA_PAUSE_SVG = 'PAUSE', HA_PLAY_SVG = 'PLAY', HA_MUTE_SVG = 'MUTE', HA_VOL_SVG = 'VOL';
function mkNode(attrs, text) {
  const n = {
    attrs: Object.assign({}, attrs || {}), textContent: text || '', innerHTML: '',
    value: '', max: '', disabled: false, _props: {}, _classes: {}, _children: {},
    style: { setProperty(k, v) { n._props[k] = v; } },
    classList: { toggle(c, on) { n._classes[c] = !!on; } },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; },
    setAttribute(k, v) { this.attrs[k] = String(v); },
    querySelector(sel) { return this._children[sel] || null; }
  };
  return n;
}
const seek = mkNode({}); const posNode = mkNode({}, '0:00'); const durNode = mkNode({}, '0:00');
const stateNode = mkNode({}, '待机');
const hero = mkNode({ 'aria-pressed': 'false', 'aria-label': '播放Song' }); hero.innerHTML = 'PLAY';
const ctl = mkNode({ 'aria-label': '播放' }); ctl.innerHTML = 'PLAY';
const prev = mkNode({}); const next = mkNode({});
const mute = mkNode({ 'aria-label': '静音' }); mute.innerHTML = 'VOL';
const volInput = mkNode({}); volInput.value = '30';
const volNum = mkNode({}, '30');
const shuffleBtn = mkNode({ 'aria-pressed': 'false' });
const repeatBtn = mkNode({ 'aria-pressed': 'false' });
const repeatText = mkNode({}, '循环：关'); repeatBtn._children['.media-btn-txt'] = repeatText;
const srcSelect = mkNode({}); srcSelect.value = 'Old';
const album = mkNode({}, 'OldAlbum');
const artImg = mkNode({ 'src': 'old.jpg' });
const title = mkNode({}, 'Song');
const track = mkNode({}, 'OldTrack');
const artist = mkNode({}, 'OldArtist');
const map = {
  'input[data-ha-seek]': seek, '[data-ha-media-pos]': posNode, '[data-ha-media-dur]': durNode,
  '.ha-detail-state': stateNode, '.ha-detail-power': hero,
  '.media-btn[data-ha-media]': ctl, '.media-btn[data-ha-media-prev]': prev,
  '.media-btn[data-ha-media-next]': next, '.media-btn[data-ha-media-mute]': mute,
  'input[data-ha-volume]': volInput, '.media-vol-num': volNum,
  '.media-btn[data-ha-shuffle]': shuffleBtn, '.media-btn[data-ha-repeat]': repeatBtn,
  'select[data-ha-media-source]': srcSelect, '.ha-detail-album': album,
  '.media-art img': artImg, '.sheet-title': title,
  '.ha-detail-track': track, '.ha-detail-artist': artist
};
const panel = mkNode({ 'data-ha-type': 'media_player' });
panel.querySelector = sel => map[sel] || null;
let active = null;
const document = {
  getElementById(id) { return id === 'haDetailPanel' ? panel : null; },
  get activeElement() { return active; }
};
let busySeek = false, busyVol = false;
function userInteracting(el) {
  if (el === seek) return busySeek;
  if (el === volInput) return busyVol;
  return false;
}
function haClock(sec) {
  const n = Math.max(0, Math.floor(Number(sec) || 0));
  return Math.floor(n / 60) + ':' + String(n % 60).padStart(2, '0');
}
""" + _extract("_haRepeatLabel") + "\n" + _extract("_haMediaStructSig") + "\n" + \
        _extract("_haDetailPatchMedia") + r"""
const d0 = {
  domain: 'media_player', entity_id: 'media_player.live', name: 'Song', online: true,
  playing: false, on: false, duration: 200, position: 0, volume: 30, muted: false,
  shuffle: false, repeat: 'off', source: 'Old', sources: ['Old', 'Spotify'],
  can_source: true, can_shuffle: true, can_repeat: true, can_prev: true, can_next: true,
  can_volume: true, can_mute: true, art: 'old.jpg', album: 'OldAlbum',
  track: 'OldTrack', artist: 'OldArtist'
};
panel._haMediaStruct = _haMediaStructSig(d0);
const d1 = Object.assign({}, d0, {
  playing: true, on: true, duration: 250, position: 10, volume: 55, muted: true,
  shuffle: true, repeat: 'all', source: 'Spotify', art: 'new.jpg', album: 'NewAlbum',
  track: 'NewTrack', artist: 'NewArtist', name: 'NewSong'
});
let bad = 0;
function want(c, m) { if (!c) { console.log('FAIL ' + m); bad++; } }
const ok = _haDetailPatchMedia(d1);
want(ok === true, '结构未变时应返回 true');
want(panel.getAttribute('data-ha-muted') === '1', '面板 data-ha-muted 没同步');
want(panel.getAttribute('data-ha-shuffle-on') === '1', '面板 data-ha-shuffle-on 没同步');
want(panel.getAttribute('data-ha-repeat-mode') === 'all', '面板 data-ha-repeat-mode 没同步');
want(panel.getAttribute('data-ha-on') === '1', '面板 data-ha-on 没同步');
want(seek.max === '250' && seek.value === '10', '进度条 max/value 没更新: ' + seek.max + '/' + seek.value);
want(seek._props['--fill'] === '4.0%', '进度填充没更新: ' + seek._props['--fill']);
want(posNode.textContent === '0:10' && durNode.textContent === '4:10', '时间文本没更新');
want(stateNode.textContent === '播放中', '状态文本没更新');
want(hero.attrs['aria-pressed'] === 'true' && hero.attrs['aria-label'] === '暂停NewSong',
     'hero aria 没同步: ' + JSON.stringify(hero.attrs));
want(hero._classes['is-on'] === true && hero.innerHTML === 'PAUSE', 'hero 图标/active 没同步');
want(ctl.attrs['aria-label'] === '暂停' && ctl.innerHTML === 'PAUSE', '播放按钮图标/aria 没同步');
want(mute.attrs['aria-label'] === '取消静音' && mute.innerHTML === 'MUTE' && mute.disabled === false,
     '静音钮状态没同步');
want(volInput.value === '55' && volInput._props['--val'] === '55%' && volNum.textContent === '55',
     '音量滑杆/数字没同步');
want(shuffleBtn._classes.active === true && shuffleBtn.attrs['aria-pressed'] === 'true',
     '随机按钮 active/aria 没同步');
want(repeatBtn.attrs['aria-pressed'] === 'true' && repeatText.textContent === '循环：列表',
     '循环按钮 aria/文案没同步: ' + repeatText.textContent);
want(srcSelect.value === 'Spotify', '音源下拉没回写: ' + srcSelect.value);
want(album.textContent === 'NewAlbum', '专辑名没同步');
want(artImg.attrs['src'] === 'new.jpg', '封面地址没同步');
want(title.textContent === 'NewSong', '标题名没同步');
want(track.textContent === 'NewTrack' && artist.textContent === 'NewArtist', '曲名/艺人没同步');
want(prev.disabled === false && next.disabled === false, '上一曲/下一曲 disabled 不对');

// 拖动中：进度条的值/最大值不能动，但时长文本照常更新（W4）
busySeek = true;
const d2 = Object.assign({}, d1, { duration: 300, position: 99 });
const ok2 = _haDetailPatchMedia(d2);
want(ok2 === true, '拖动中结构未变应返回 true');
want(seek.value === '10' && seek.max === '250', '拖动中的进度条被服务端旧值覆写了: ' + seek.value + '/' + seek.max);
want(durNode.textContent === '5:00', '拖动中时长文本没更新');
want(posNode.textContent === '0:10', '拖动中当前时间文本被覆写了');
busySeek = false;
_haDetailPatchMedia(d2);
want(seek.value === '99' && seek.max === '300', '松手后进度条没恢复同步');

// 结构变化（can_shuffle 消失）→ 返回 false，让上层整块重绘
const d3 = Object.assign({}, d2, { can_shuffle: false });
want(_haDetailPatchMedia(d3) === false, '结构变化时必须返回 false 交回整块重绘');

if (bad) { console.log('W4 媒体 patch 真跑不符: ' + bad + ' 处'); process.exit(1); }
console.log('OK');
"""
    _run_node(harness)


# ════════════════════════════════════════════════════════════════════
# W7 状态位 / 控件位分离
# ════════════════════════════════════════════════════════════════════
def test_state_attrs_and_control_attrs_have_distinct_names():
    sel = JS[JS.index("function haHandleAction(event) {"):]
    sel = sel[:sel.index("if (!target) return;")]
    assert "[data-ha-shuffle]" in sel and "[data-ha-repeat]" in sel, "按钮控件标记被误删"
    assert "data-ha-shuffle-on" not in sel and "data-ha-repeat-mode" not in sel, \
        "状态位又混进 closest 选择器（W7）"
    act = _extract("haHandleAction")
    assert "card.getAttribute('data-ha-shuffle-on')" in act
    assert "card.setAttribute('data-ha-shuffle-on'" in act
    assert "card.getAttribute('data-ha-repeat-mode')" in act
    assert "card.setAttribute('data-ha-repeat-mode'" in act
    assert "card.getAttribute('data-ha-shuffle')" not in act
    assert "card.setAttribute('data-ha-shuffle'," not in act
    detail = _extract("renderHaDetail")
    assert "setAttribute('data-ha-shuffle-on'" in detail
    assert "setAttribute('data-ha-repeat-mode'" in detail
    assert "setAttribute('data-ha-shuffle'," not in detail
    assert "setAttribute('data-ha-repeat'," not in detail
    row = _extract("haMediaRow")
    assert "data-ha-shuffle-on=" in row and "data-ha-repeat-mode=" in row
    generic = _extract("haDeviceCard")
    assert "data-ha-shuffle-on=" in generic and "data-ha-repeat-mode=" in generic
    assert "data-ha-shuffle=\"" not in generic and "data-ha-repeat=\"" not in generic, \
        "通用卡片仍在写旧的控件同名状态位"


def test_shuffle_toggle_reads_and_writes_state_attr_in_node():
    harness = r"""
const calls = [];
const panel = {
  attrs: { 'data-ha-entity': 'media_player.live', 'data-ha-shuffle-on': '0',
           'data-ha-repeat-mode': 'off' },
  getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; },
  setAttribute(k, v) { this.attrs[k] = String(v); }
};
function haActionScope() { return panel; }
function haCallService(domain, service, data) {
  calls.push({ domain, service, data }); return Promise.resolve(true);
}
function haRunAction(button, task) { return Promise.resolve().then(task); }
""" + _extract("_haRepeatLabel") + "\n" + _extract("haHandleAction") + r"""
function mkBtn(attrs) {
  return {
    attrs: attrs,
    hasAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k); },
    matches() { return false; }
  };
}
(async function () {
  const shuffleBtn = mkBtn({ 'data-ha-shuffle': '1' });
  haHandleAction({ target: { closest() { return shuffleBtn; } } });
  await new Promise(r => setTimeout(r, 10));
  if (calls.length !== 1 || calls[0].service !== 'shuffle_set' || calls[0].data.shuffle !== true) {
    console.log('随机播放第一发不对: ' + JSON.stringify(calls)); process.exit(1);
  }
  if (panel.attrs['data-ha-shuffle-on'] !== '1') {
    console.log('状态位 data-ha-shuffle-on 没写成 1: ' + JSON.stringify(panel.attrs)); process.exit(1);
  }
  if (Object.prototype.hasOwnProperty.call(panel.attrs, 'data-ha-shuffle')) {
    console.log('面板被写入了控件同名属性 data-ha-shuffle'); process.exit(1);
  }
  // 第二轮读到的必须是刚写的状态位（1）→ 发 false
  haHandleAction({ target: { closest() { return shuffleBtn; } } });
  await new Promise(r => setTimeout(r, 10));
  if (calls.length !== 2 || calls[1].service !== 'shuffle_set' || calls[1].data.shuffle !== false) {
    console.log('随机播放第二发不对（状态位没被读到）: ' + JSON.stringify(calls)); process.exit(1);
  }
  // 循环：off → all
  const repeatBtn = mkBtn({ 'data-ha-repeat': '1' });
  haHandleAction({ target: { closest() { return repeatBtn; } } });
  await new Promise(r => setTimeout(r, 10));
  if (calls.length !== 3 || calls[2].service !== 'repeat_set' || calls[2].data.repeat !== 'all') {
    console.log('循环切换不对: ' + JSON.stringify(calls)); process.exit(1);
  }
  if (panel.attrs['data-ha-repeat-mode'] !== 'all') {
    console.log('状态位 data-ha-repeat-mode 没更新: ' + JSON.stringify(panel.attrs)); process.exit(1);
  }
  console.log('OK');
})();
"""
    _run_node(harness)


# ════════════════════════════════════════════════════════════════════
# W9 共享在飞锁
# ════════════════════════════════════════════════════════════════════
def test_refresh_functions_share_one_lock():
    assert JS.count("let _refreshRoundBusy = false;") == 1, "共享在飞锁声明缺失/重复"
    assert "_refreshAllBusy" not in JS, "旧的手动独立锁还在（会与自动轮询并发）"
    assert "_silentRefreshing" not in JS, "旧的静默独立锁还在（会与手动刷新并发）"
    for fn in ("refreshAll", "silentRefresh"):
        body = _extract(fn)
        assert "if (_refreshRoundBusy) return;" in body, "%s 没检查共享锁" % fn
        assert "_refreshRoundBusy = true;" in body, "%s 没上锁" % fn
        assert "_refreshRoundBusy = false;" in body, "%s 没在 finally 解锁" % fn
    # 落定期也看同一把锁，避免手动刷新期间再叠 2s 轮询
    assert "if (_refreshRoundBusy)" in _extract("settleTick")


def test_refresh_all_and_silent_refresh_do_not_overlap_in_node():
    harness = r"""
let _refreshRoundBusy = false;
const calls = { svc: 0, hub: 0, gw: 0, ha: 0, entry: 0, upd: 0, mark: 0 };
function checkServiceStatus() { calls.svc++; return Promise.resolve(); }
function loadRemoteControl() { calls.hub++; return Promise.resolve(); }
function loadGateways() { calls.gw++; return Promise.resolve(true); }
function loadHaDevices() { calls.ha++; return Promise.resolve(true); }
function markPanelSynced() { calls.mark++; }
function renderSyncTip() {}
function _entrySetNeedsRebuild() { calls.entry++; return Promise.resolve(true); }
async function updateGatewayDevices() { calls.upd++; return true; }
const GATEWAY_SN_BY_ENTRY = { e1: 'SN-1' };
const document = {
  getElementById(id) {
    if (id !== 'gatewayContainer') return null;
    return { querySelectorAll() { return [{ id: 'gw-e1' }]; } };
  }
};
""" + _extract("refreshAll") + "\n" + _extract("silentRefresh") + r"""
let bad = 0;
function want(c, m) { if (!c) { console.log('FAIL ' + m); bad++; } }
(async function () {
  const p1 = refreshAll();
  const p2 = silentRefresh();   // 同一 tick：此时 refreshAll 正卡在 await
  await Promise.all([p1, p2]);
  want(calls.svc === 1, '手动/自动两轮并发跑了 checkServiceStatus: ' + calls.svc);
  want(calls.gw === 1, '手动/自动两轮并发跑了 loadGateways: ' + calls.gw);
  want(calls.ha === 1, '手动/自动两轮并发跑了 loadHaDevices: ' + calls.ha);
  want(calls.mark === 1, '成功轮次应 markPanelSynced 一次: ' + calls.mark);
  // 第一轮结束后锁必须释放，下一轮才进得去
  await silentRefresh();
  want(calls.svc === 2, '锁没释放——下一轮静默刷新被永久挡住: ' + calls.svc);
  if (bad) { console.log('W9 共享锁真跑不符: ' + bad + ' 处'); process.exit(1); }
  console.log('OK');
})();
"""
    _run_node(harness)


# ════════════════════════════════════════════════════════════════════
# W11 新卡型键盘可达
# ════════════════════════════════════════════════════════════════════
def test_tile_media_sensor_cards_are_keyboard_focusable():
    for fn in ("haTileCard", "haMediaRow", "haSensorChip"):
        body = _extract(fn)
        assert 'tabindex="0"' in body, "%s 仍不能被键盘 Tab 到（W11）" % fn
    generic = _extract("haDeviceCard")
    assert 'tabindex="0"' in generic, "通用卡片 tabindex 被误删"
    # 键盘打开逻辑仍要求焦点落在卡片本身
    bind = _extract("bindHaControls")
    assert "event.target !== card" in bind and "openHaDetail(" in bind
