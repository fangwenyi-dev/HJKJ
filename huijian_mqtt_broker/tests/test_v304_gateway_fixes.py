# -*- coding: utf-8 -*-
"""v3.0.4 网关审计修复回归钉桩。

覆盖：
1. WS 令牌安装级共享/全条目继承：多网关、后建条目、WS 关闭/禁用后重新启用、
   删除承载条目、HA 重启、改回公开默认；
2. ha_bridge.async_control blocking=True + 超时映射：服务校验失败/超时/成功，
   失败不得自动重试；
3. 媒体详情 can_seek=false 不渲染可拖进度条，结构签名变化触发重绘；
4. native-assist.js supported() 覆盖顶层 Ingress，保留 Android 浏览器与原生桥；
5. P3：成员名额读取失败文案、成员码清理、房间按钮非法引号、CSS 主题 token。
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace

from custom_components.window_controller_gateway import (
    config_flow as cf_mod,
    ha_bridge,
    persist,
    ws_gateway as wsg,
)
from custom_components.window_controller_gateway.const import (
    CONF_WS_GATEWAY_ENABLED,
    CONF_WS_GATEWAY_PORT,
    CONF_WS_GATEWAY_TOKEN,
    DEFAULT_WS_GATEWAY_TOKEN,
    DOMAIN,
    WS_GATEWAY_SHARED_TOKEN_KEY,
)

ROOT = Path(__file__).resolve().parents[1]
WWW = ROOT / "www"
JS = (WWW / "js" / "huijian.js").read_text(encoding="utf-8")
CSS_HA = (WWW / "css" / "ha-devices.css").read_text(encoding="utf-8")
CSS_STARSEA = (WWW / "css" / "starsea.css").read_text(encoding="utf-8")
NATIVE_JS = WWW / "js" / "native-assist.js"
DONOR_JS = ROOT.parent / "huijian_voice" / "www" / "js" / "native-assist.js"
CUSTOM = "install-shared-token-1"


# ============================================================================
# 通用替身
# ============================================================================

class _Entry:
    def __init__(self, entry_id, options, disabled_by=None):
        self.entry_id = entry_id
        self.options = dict(options)
        self.disabled_by = disabled_by
        self.data = {}


class _CE:
    def __init__(self, entries):
        self.entries = entries
        self.updates = []

    def async_entries(self, domain):
        assert domain == DOMAIN
        return list(self.entries)

    def async_update_entry(self, entry, options=None, **kwargs):
        if options is not None:
            entry.options = dict(options)
            self.updates.append((entry.entry_id, dict(options)))


async def _executor(fn, *args):
    return fn(*args)


def _hass(tmp_path, entries):
    return SimpleNamespace(
        data={DOMAIN: {}},
        config=SimpleNamespace(config_dir=str(tmp_path)),
        config_entries=_CE(entries),
        async_add_executor_job=_executor,
    )


def _data_file(tmp_path):
    return tmp_path / persist.PERSISTENT_DATA_FILE


def _read_data(tmp_path):
    return json.loads(_data_file(tmp_path).read_text(encoding="utf-8"))


# ============================================================================
# 1. WS 令牌：安装级共享 + 全条目继承
# ============================================================================

def test_custom_token_survives_multigateway_new_entries_reenable_delete_and_restart(tmp_path):
    entries = [
        _Entry("e1", {CONF_WS_GATEWAY_TOKEN: DEFAULT_WS_GATEWAY_TOKEN}),
        _Entry("e2", {CONF_WS_GATEWAY_ENABLED: False,
                      CONF_WS_GATEWAY_TOKEN: DEFAULT_WS_GATEWAY_TOKEN}),
        _Entry("e3", {CONF_WS_GATEWAY_ENABLED: True,
                      CONF_WS_GATEWAY_TOKEN: DEFAULT_WS_GATEWAY_TOKEN},
               disabled_by="user"),
    ]
    hass = _hass(tmp_path, entries)
    srv = wsg.WsGatewayServer(hass, port=9001, token="current1")
    assert asyncio.run(srv._persist_token(CUSTOM, "current1")) is True

    # 当时所有条目（含 WS 关闭/被禁用）都继承新令牌
    assert [e.options[CONF_WS_GATEWAY_TOKEN] for e in entries] == [CUSTOM] * 3
    assert hass.data[DOMAIN][WS_GATEWAY_SHARED_TOKEN_KEY] == CUSTOM
    assert _read_data(tmp_path)["ws_gateway_token"] == CUSTOM

    # 后建条目：由 ConfigFlow 创建时继承当前生效自定义令牌（运行态仍按条目值）
    e4 = _Entry("e4", {CONF_WS_GATEWAY_TOKEN: wsg.ws_gateway_inherited_token(hass)})
    entries.append(e4)
    assert wsg.ws_gateway_wanted(hass) == (9001, CUSTOM)

    # 禁用承载条目 e1
    entries[0].disabled_by = "user"
    assert wsg.ws_gateway_wanted(hass) == (9001, CUSTOM)

    # 删除承载条目 e1
    entries.remove(entries[0])
    assert wsg.ws_gateway_wanted(hass) == (9001, CUSTOM)

    # WS 关闭的 e2 重新开启
    entries[0].options[CONF_WS_GATEWAY_ENABLED] = True
    assert wsg.ws_gateway_wanted(hass) == (9001, CUSTOM)

    # disabled_by 的 e3 重新启用
    entries[1].disabled_by = None
    assert wsg.ws_gateway_wanted(hass) == (9001, CUSTOM)

    # HA 重启：从持久化文件恢复共享槽
    hass2 = _hass(tmp_path, list(entries))
    asyncio.run(persist.load_persistent_data(hass2))
    assert hass2.data[DOMAIN][WS_GATEWAY_SHARED_TOKEN_KEY] == CUSTOM
    assert wsg.ws_gateway_wanted(hass2) == (9001, CUSTOM)

    # 重启但没有共享槽（旧版本/文件缺失）：条目 options 已全量继承，仍不回退
    hass3 = _hass(tmp_path, list(entries))
    assert wsg.ws_gateway_wanted(hass3) == (9001, CUSTOM)

    # 删除全部条目后再新建：共享槽仍让新条目继承自定义令牌
    hass2.config_entries.entries.clear()
    assert wsg.ws_gateway_wanted(hass2) is None
    inherited = wsg.ws_gateway_inherited_token(hass2)
    assert inherited == CUSTOM
    hass2.config_entries.entries.append(
        _Entry("e-new", {CONF_WS_GATEWAY_TOKEN: inherited}))
    assert wsg.ws_gateway_wanted(hass2) == (9001, CUSTOM)


def test_token_reset_to_public_default_is_not_sticky(tmp_path):
    entries = [_Entry("e1", {CONF_WS_GATEWAY_TOKEN: CUSTOM}), _Entry("e2", {})]
    hass = _hass(tmp_path, entries)
    srv = wsg.WsGatewayServer(hass, port=9001, token=CUSTOM)
    assert asyncio.run(srv._persist_token(DEFAULT_WS_GATEWAY_TOKEN, CUSTOM)) is True
    assert [e.options.get(CONF_WS_GATEWAY_TOKEN, DEFAULT_WS_GATEWAY_TOKEN)
            for e in entries] == [DEFAULT_WS_GATEWAY_TOKEN, DEFAULT_WS_GATEWAY_TOKEN]
    assert WS_GATEWAY_SHARED_TOKEN_KEY not in hass.data[DOMAIN]
    assert "ws_gateway_token" not in _read_data(tmp_path)
    assert wsg.ws_gateway_wanted(hass) == (9001, DEFAULT_WS_GATEWAY_TOKEN)


def test_options_flow_custom_token_inherits_to_other_entries_and_disk(tmp_path):
    entries = [
        _Entry("e1", {CONF_WS_GATEWAY_TOKEN: "old-token-1",
                      CONF_WS_GATEWAY_ENABLED: True, CONF_WS_GATEWAY_PORT: 9001}),
        _Entry("e2", {CONF_WS_GATEWAY_ENABLED: False}),
        _Entry("e3", {}, disabled_by="user"),
    ]
    hass = _hass(tmp_path, entries)
    flow = object.__new__(cf_mod.OptionsFlow)
    flow._config_entry = entries[0]
    flow.hass = hass
    captured = {}

    def _create(title="", data=None):
        captured.update(data or {})
        return {"type": "create_entry", "data": data}

    flow.async_create_entry = _create
    flow.async_show_form = lambda **kw: {"type": "form", **kw}
    form = {
        "discovery_interval": 300,
        "auto_discovery": True,
        "debug_logging": False,
        CONF_WS_GATEWAY_ENABLED: True,
        CONF_WS_GATEWAY_PORT: 9001,
        CONF_WS_GATEWAY_TOKEN: "new-token-2",
    }
    asyncio.run(flow.async_step_options(form))
    assert captured[CONF_WS_GATEWAY_TOKEN] == "new-token-2"
    assert [e.options.get(CONF_WS_GATEWAY_TOKEN) for e in entries[1:]] == [
        "new-token-2", "new-token-2"]
    assert hass.data[DOMAIN][WS_GATEWAY_SHARED_TOKEN_KEY] == "new-token-2"
    assert _read_data(tmp_path)["ws_gateway_token"] == "new-token-2"


def test_legacy_custom_token_on_dormant_entry_does_not_override_runtime(tmp_path):
    entries = [
        _Entry("e-on-default", {}),
        _Entry("e-off-custom", {CONF_WS_GATEWAY_ENABLED: False,
                                CONF_WS_GATEWAY_TOKEN: "legacy-token-1"}),
    ]
    hass = _hass(tmp_path, entries)
    # v3.0.4 运行口径：首个未禁用且 WS 开启条目决定令牌，休眠条目的旧值不上位
    assert wsg.ws_gateway_wanted(hass) == (9001, DEFAULT_WS_GATEWAY_TOKEN)
    asyncio.run(wsg._async_migrate_shared_ws_token(hass))
    assert WS_GATEWAY_SHARED_TOKEN_KEY not in hass.data[DOMAIN]
    assert wsg.ws_gateway_wanted(hass) == (9001, DEFAULT_WS_GATEWAY_TOKEN)


def test_migration_prefers_enabled_entry_token_over_disabled_entry(tmp_path):
    entries = [
        _Entry("e-off", {CONF_WS_GATEWAY_TOKEN: "disabled-token-1"},
               disabled_by="user"),
        _Entry("e-on", {CONF_WS_GATEWAY_TOKEN: "enabled-token-1"}),
    ]
    hass = _hass(tmp_path, entries)
    asyncio.run(wsg._async_migrate_shared_ws_token(hass))
    assert hass.data[DOMAIN][WS_GATEWAY_SHARED_TOKEN_KEY] == "enabled-token-1"
    assert wsg.ws_gateway_wanted(hass) == (9001, "enabled-token-1")


def test_explicit_empty_shared_token_means_no_auth_and_survives_restart(tmp_path):
    """D-1：空串=不认证是合法自定义形态，不能被 truthiness 当成未设置回退默认。"""
    entries = [_Entry("e1", {})]
    hass = _hass(tmp_path, entries)
    asyncio.run(wsg.async_store_ws_gateway_token(hass, "", source_entry_id="e1"))
    # OptionsFlow 的 source entry 由 HA 在返回后落盘；测试补上这一步
    entries[0].options[CONF_WS_GATEWAY_TOKEN] = ""
    assert hass.data[DOMAIN][WS_GATEWAY_SHARED_TOKEN_KEY] == ""
    assert wsg.ws_gateway_wanted(hass) == (9001, "")
    assert _read_data(tmp_path)["ws_gateway_token"] == ""

    hass2 = _hass(tmp_path, [_Entry("e1", {CONF_WS_GATEWAY_TOKEN: ""})])
    asyncio.run(persist.load_persistent_data(hass2))
    assert hass2.data[DOMAIN][WS_GATEWAY_SHARED_TOKEN_KEY] == ""
    assert wsg.ws_gateway_wanted(hass2) == (9001, "")


# ============================================================================
# 2. ha_bridge.async_control：blocking + 超时/异常如实回执
# ============================================================================

SNAPSHOT = {
    "devices": [{"id": "light.a", "entity_id": "light.a", "domain": "light",
                 "online": True}],
    "scenes": [],
    "areas": [],
}


class _Services:
    def __init__(self, mode="ok"):
        self.mode = mode
        self.calls = []

    async def async_call(self, domain, service, data, blocking=False):
        self.calls.append((domain, service, dict(data), blocking))
        if self.mode == "raise_after_yield":
            await asyncio.sleep(0)
            raise RuntimeError("service handler validation failed")
        if self.mode == "hang":
            await asyncio.sleep(30)
        return None


def _bridge_hass(mode="ok"):
    return SimpleNamespace(services=_Services(mode), data={})


def test_async_control_reports_blocking_service_handler_failure_without_retry(monkeypatch):
    monkeypatch.setattr(ha_bridge, "build_snapshot", lambda *a, **k: SNAPSHOT)
    hass = _bridge_hass("raise_after_yield")
    ok, err = asyncio.run(ha_bridge.async_control(hass, "light.a", "on"))
    assert (ok, err) == (False, "control failed")
    assert len(hass.services.calls) == 1, "服务失败后不得自动重试（防非幂等动作重复执行）"
    assert hass.services.calls[0][3] is True, "必须 blocking=True 才能看到后台 handler 失败"


def test_async_control_maps_service_timeout_without_retry(monkeypatch):
    monkeypatch.setattr(ha_bridge, "build_snapshot", lambda *a, **k: SNAPSHOT)
    monkeypatch.setattr(ha_bridge, "CONTROL_SERVICE_TIMEOUT", 0.05)
    hass = _bridge_hass("hang")
    ok, err = asyncio.run(ha_bridge.async_control(hass, "light.a", "on"))
    assert (ok, err) == (False, "control failed")
    assert len(hass.services.calls) == 1, "超时后不得自动重发服务调用"
    assert hass.services.calls[0][3] is True


def test_async_control_success_ignores_state_settle_timeout(monkeypatch):
    monkeypatch.setattr(ha_bridge, "build_snapshot", lambda *a, **k: SNAPSHOT)

    async def _settle_timeout(*a, **k):
        return False

    monkeypatch.setattr(ha_bridge, "_await_state_settled", _settle_timeout)
    monkeypatch.setattr(ha_bridge, "clear_cache", lambda hass=None: None)
    hass = _bridge_hass("ok")
    ok, err = asyncio.run(ha_bridge.async_control(hass, "light.a", "on"))
    assert (ok, err) == (True, "")
    assert len(hass.services.calls) == 1
    assert hass.services.calls[0][3] is True


# ============================================================================
# 3. 媒体详情 can_seek
# ============================================================================

def _node():
    node = os.environ.get("NODE_BIN") or shutil.which("node") or shutil.which("node.exe")
    assert node, "node 不可用，无法真跑 Web 面板函数"
    return node


def _extract_func(name: str, src: str = JS) -> str:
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


def test_media_seek_visibility_and_room_picker_attributes_run_in_node():
    script = r"""
function escapeHtml(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
    return ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'})[c];
  });
}
function haClock(sec) {
  const n = Math.max(0, Math.floor(Number(sec) || 0));
  return Math.floor(n / 60) + ':' + String(n % 60).padStart(2, '0');
}
function _haDetailHead() { return '<head>'; }
const HA_PREV_SVG = '<prev>', HA_PLAY_SVG = 'PLAY', HA_PAUSE_SVG = 'PAUSE';
const HA_NEXT_SVG = '<next>', HA_VOL_SVG = 'VOL', HA_MUTE_SVG = 'MUTE';
""" + _extract_func("_haRepeatLabel") + "\n" + \
        _extract_func("_haDetailMedia") + "\n" + \
        _extract_func("_haMediaStructSig") + "\n" + \
        _extract_func("_haRoomPickerButton") + r"""
let bad = 0;
function want(c, m) { if (!c) { console.log('FAIL ' + m); bad++; } }
const base = {
  online: true, playing: false, duration: 200, position: 30, track: 'T',
  artist: 'A', album: '', art: '', sources: [], can_prev: false, can_next: false
};
const withSeek = _haDetailMedia(Object.assign({}, base, {can_seek: true}));
const noSeek = _haDetailMedia(Object.assign({}, base, {can_seek: false}));
const legacy = _haDetailMedia(base);
want(withSeek.indexOf('data-ha-seek="1"') >= 0, 'can_seek=true 应渲染进度条');
want(noSeek.indexOf('data-ha-seek') < 0, 'can_seek=false 不得渲染可拖进度条');
want(noSeek.indexOf('media-time') < 0, 'can_seek=false 不应渲染进度时间');
want(legacy.indexOf('data-ha-seek="1"') >= 0, '老快照缺 can_seek 字段时应保持原进度条');
want(_haMediaStructSig(Object.assign({}, base, {can_seek: true})) !==
     _haMediaStructSig(Object.assign({}, base, {can_seek: false})),
     '结构签名必须包含 can_seek，变化时才会整块重绘');

const btn = _haRoomPickerButton({
  device_id: 'd1', area_id: 'a1', area_inherited: true, room: '客厅', name: '灯'
});
want(btn.indexOf('data-room-inherited="1" data-room-current-name="客厅"') >= 0,
     '房间设置按钮属性被多余引号截断: ' + btn);
want(btn.indexOf('""') < 0, '房间设置按钮仍含空属性（多余引号）: ' + btn);
console.log(bad ? 'FAILURES ' + bad : 'OK');
process.exit(bad ? 1 : 0);
"""
    _run_node(script)


# ============================================================================
# 4. native-assist.js：顶层 Ingress supported() + 保留路径
# ============================================================================

def test_native_assist_supported_includes_top_level_ingress_and_keeps_paths():
    script = r"""
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync(process.argv[2], 'utf8');

function makeDoc() {
  const root = {
    querySelector: function () { return null; },
    querySelectorAll: function () { return []; }
  };
  return {
    readyState: 'complete',
    addEventListener: function () {},
    querySelectorAll: function () { return []; },
    documentElement: root,
    body: {}
  };
}

function run(opts) {
  const opened = [];
  const messages = [];
  const doc = makeDoc();
  const win = {
    document: doc,
    navigator: { userAgent: opts.ua || 'Mozilla/5.0 (X11; Linux x86_64)' },
    location: { pathname: opts.pathname || '/', origin: 'https://ha.example' },
    isSecureContext: false,
    setTimeout: function () { return 0; },
    open: function (url, target, features) {
      opened.push({ url: url, target: target, features: features });
      return true;
    }
  };
  win.window = win;
  if (opts.topHost) {
    const host = {
      _showVoiceCommandDialog: function () { opts.dialogCalled = true; },
      hass: { enableShortcuts: true, auth: { external: { config: { hasAssist: false } } } }
    };
    const topDoc = {
      body: {},
      documentElement: {
        querySelector: function (sel) { return sel === 'home-assistant' ? host : null; },
        querySelectorAll: function () { return []; }
      }
    };
    win.top = { document: topDoc };
  } else {
    win.top = win;
  }
  if (opts.v2) {
    win.externalAppV2 = { postMessage: function (msg) { messages.push(msg); } };
  }
  const sandbox = {
    window: win, document: doc, navigator: win.navigator, location: win.location,
    console: console, setTimeout: win.setTimeout, clearTimeout: function () {},
    Array: Array, String: String, JSON: JSON, Object: Object, RegExp: RegExp
  };
  vm.runInNewContext(src, sandbox);
  return { win: win, opened: opened, messages: messages, dialog: opts };
}

let bad = 0;
function want(c, m) { if (!c) { console.log('FAIL ' + m); bad++; } }

let r = run({ pathname: '/api/hassio_ingress/abc/', ua: 'Mozilla/5.0 (X11; Linux x86_64)' });
want(r.win.HuijianHaAssist.supported() === true, '顶层 Ingress 应显示语音入口');
want(r.win.HuijianHaAssist.open() === true, '顶层 Ingress open 应走 ?conversation=1');
want(r.opened.length === 1 && r.opened[0].url === 'https://ha.example/?conversation=1',
     '顶层 Ingress 未打开 ?conversation=1: ' + JSON.stringify(r.opened));

r = run({ pathname: '/local/panel/', ua: 'Mozilla/5.0 (X11; Linux x86_64)' });
want(r.win.HuijianHaAssist.supported() === false, '普通桌面顶层面板不应显示');

r = run({ pathname: '/local/panel/', ua: 'Mozilla/5.0 (Linux; Android 14) Mobile' });
want(r.win.HuijianHaAssist.supported() === true, '普通 Android 浏览器应保留深链入口');
want(r.win.HuijianHaAssist.open() === false, 'Android 直连页应返回 false 让深链自然跳转');

r = run({ pathname: '/api/hassio_ingress/abc/', ua: 'Mozilla/5.0 (X11; Linux x86_64)',
          topHost: true });
want(r.win.HuijianHaAssist.supported() === true, 'Ingress iframe 有父 HA 前端应显示');
want(r.win.HuijianHaAssist.open() === true, '应调用父前端 HA 语音对话框');
want(r.dialog && r.dialog.dialogCalled === true, '未调用 _showVoiceCommandDialog');
want(r.opened.length === 0, '同源 HA 前端可用时不应新开标签页');

r = run({ pathname: '/local/panel/', ua: 'Android', v2: true });
want(r.win.HuijianHaAssist.supported() === true, 'V2 原生桥应显示');
want(r.win.HuijianHaAssist.open() === true, 'V2 原生桥 open 应成功');
want(r.opened.length === 0, '原生桥可用时不应走 web fallback');
want(r.messages.length === 1, 'V2 原生桥应发一条消息');
const msg = JSON.parse(r.messages[0]);
want(msg.type === 'externalBus' && msg.payload &&
     msg.payload.type === 'assist/show' &&
     msg.payload.payload.pipeline_id === 'preferred',
     'V2 原生桥 envelope 不对: ' + r.messages[0]);

console.log(bad ? 'FAILURES ' + bad : 'OK');
process.exit(bad ? 1 : 0);
"""
    with tempfile.TemporaryDirectory() as d:
        probe = Path(d) / "native_probe.js"
        probe.write_text(script, encoding="utf-8")
        r = subprocess.run([_node(), str(probe), str(NATIVE_JS)],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=60)
    assert r.returncode == 0 and "OK" in (r.stdout or ""), \
        "native-assist node 真跑失败：\nSTDOUT:\n%s\nSTDERR:\n%s" % (r.stdout, r.stderr)
    if DONOR_JS.exists():
        assert NATIVE_JS.read_bytes() == DONOR_JS.read_bytes(), \
            "语音加载项副本必须与网关副本逐字节一致"


def test_native_assist_supported_checks_top_level_ingress_source():
    src = NATIVE_JS.read_text(encoding="utf-8")
    body = _extract_func("supported", src)
    assert "/api/hassio_ingress/" in body
    assert "top === window" in body
    assert "isAndroid()" in body
    assert "!!findBridge()" in body


# ============================================================================
# 5. P3：成员名额/成员码/房间按钮/CSS token
# ============================================================================

def test_hub_members_left_reports_read_failure_not_remaining_quota():
    assert "else if (readFailed) leftEl.textContent = '成员名额读取失败';" in JS
    assert "else leftEl.textContent = '剩余 ' + Math.max(0, max - list.length) + ' 个成员名额';" in JS


def test_hub_member_code_cleared_on_failure_and_when_no_code():
    body = _extract_func("applyHubStatus")
    assert "const memberCodeEl = document.getElementById('hubMemberCode');" in body
    assert "if (memberCodeEl) memberCodeEl.textContent = '';" in body
    qr_body = _extract_func("renderMemberQr")
    assert "if (!code || !window.HjQr)" in qr_body
    assert "if (codeEl) codeEl.textContent = '';" in qr_body


def test_ha_room_picker_has_no_extra_quote():
    body = _extract_func("_haRoomPickerButton")
    assert "data-room-inherited=\"' + (d.area_inherited === true ? '1' : '0') + '\"'" in body
    assert "'\"\" data-room-current-name" not in body
    assert "' data-room-current-name=\"'" in body


def test_ha_devices_css_uses_defined_theme_token():
    assert "--text-muted" not in CSS_HA, "ha-devices.css 仍引用未定义的 --text-muted"
    assert CSS_HA.count("var(--sea-muted)") == 5
    assert "--sea-muted:" in CSS_STARSEA


def test_hub_members_left_and_member_qr_run_in_node():
    script = r"""
function mkEl() {
  return {
    textContent: '', hidden: false, disabled: false, title: '', className: '',
    type: '', children: [], onclick: null,
    appendChild: function (c) { this.children.push(c); },
    setAttribute: function (k, v) { this['attr_' + k] = String(v); }
  };
}
const ids = {};
['hubMembers', 'hubMembersEmpty', 'hubMembersCount', 'addMemberBtn', 'hubMembersLeft']
  .forEach(function (id) { ids[id] = mkEl(); });
const document = {
  getElementById: function (id) { return ids[id] || null; },
  createElement: function () { return mkEl(); }
};
""" + _extract_func("membersReadFailed") + "\n" + \
        _extract_func("membersText") + "\n" + \
        _extract_func("ttlMinutes") + "\n" + \
        _extract_func("renderMembers") + r"""
let bad = 0;
function want(c, m) { if (!c) { console.log('FAIL ' + m); bad++; } }
renderMembers({
  enabled: true, membersSupported: true, membersLoadedAt: 1, membersMax: 8,
  lastOpError: 'members_unavailable',
  members: [{mid: '1', openidMasked: 'o'}]
});
want(ids.hubMembersLeft.textContent === '成员名额读取失败',
     '读取失败时仍显示剩余名额: ' + ids.hubMembersLeft.textContent);
want(ids.hubMembersCount.textContent === '1 / 8 人（列表可能已过期）',
     '读取失败时已有列表的人数口径被改动: ' + ids.hubMembersCount.textContent);
renderMembers({enabled: true, membersSupported: true, membersLoadedAt: 1,
               membersMax: 8, members: []});
want(ids.hubMembersLeft.textContent === '剩余 8 个成员名额',
     '正常空列表应显示剩余名额: ' + ids.hubMembersLeft.textContent);
renderMembers(null);
want(ids.hubMembersLeft.textContent === '—',
     '未启用/读取失败分支应显示 —: ' + ids.hubMembersLeft.textContent);
console.log(bad ? 'FAILURES ' + bad : 'OK');
process.exit(bad ? 1 : 0);
"""
    _run_node(script)
