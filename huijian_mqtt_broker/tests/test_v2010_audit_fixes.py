"""v2.0.10 审计修复回归钉（2026-12-13）。

覆盖本次修复的真实缺陷；每条都钉"旧形态会红、新形态必须绿"的行为面：
Q-02 发现代理不被非 UTF-8/超长行杀死；Q-03 pair 广播如实 ack；
Q-04 升级徽章不写坏图标按钮；Q-05 去重命中补 ACK；Q-06 缺参拒绝下发；
Q-07 异网关分支不在 Executor 线程读 HA 内部表；Q-08 reload 窗口回上一份
完整快照；Q-09 reload 不停 hub 长连；Q-10 禁用等待条目不再被谎报"耳朵就位"；
Q-14 HA 删除子设备后不再复活。

附：Q-01「255 未校准」在复审阶段被 e2e 反证——它是 v1.7.20 用户拍板的
"方案 a"（按开/关物理端点近似），不是缺陷；本文件改为正向钉住该语义。
"""
import asyncio
import importlib.util
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

import custom_components.window_controller_gateway as pkg
from custom_components.window_controller_gateway.device_manager import (
    WindowControllerDeviceManager,
)
from custom_components.window_controller_gateway.mqtt_handler import (
    WindowControllerMQTTHandler,
)
from custom_components.window_controller_gateway.ws_gateway import WsGatewayServer
from custom_components.window_controller_gateway.const import (
    CONF_GATEWAY_SN,
    DEVICE_TO_GATEWAY_MAPPING,
    DOMAIN,
    GLOBAL_MANUALLY_REMOVED_DEVICES,
)

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
PKG = ROOT / "custom_components" / "window_controller_gateway"

_spec = importlib.util.spec_from_file_location(
    "gateway_discovery_proxy", ROOT / "gateway_discovery_proxy.py")
gdp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gdp)

GW = "100199990001"
DEV = "500500000001"


class _Hass:
    def __init__(self, data=None):
        self.data = {DOMAIN: data if data is not None else {}}
        self.config = SimpleNamespace(config_dir="/config")
        self.loop = None

    def async_create_task(self, coro, **kw):
        if asyncio.iscoroutine(coro):
            coro.close()
        return None


class _DM:
    def __init__(self, devices=None):
        self.devices = dict(devices or {})
        self.calls = []

    def get_device(self, sn):
        return self.devices.get(sn)

    async def update_device_status(self, sn, status, attrs=None):
        self.calls.append((sn, status, attrs))
        if sn in self.devices:
            if status is not None:
                self.devices[sn]["status"] = status
            self.devices[sn].setdefault("attributes", {}).update(attrs or {})


def _handler(dm=None, hass=None):
    return WindowControllerMQTTHandler(hass or _Hass(), GW, dm or _DM())


# ==================== Q-01（复审）：255=未校准按"方案 a"近似端点 ====================

class TestUncalibratedTravelIsIntentional:
    """255 不是缺陷：v1.7.20 用户拍板按开/关物理端点近似，e2e 钉住 100。"""

    @pytest.mark.asyncio
    async def test_002_255_is_open_endpoint(self):
        dm = _DM({DEV: {"sn": DEV, "status": "unknown", "attributes": {}}})
        h = _handler(dm)
        await h._update_device_attributes(DEV, {"r_travel": 255})
        assert dm.calls[-1][1] == "open", "255 必须维持 open（方案 a，勿再改）"
        assert dm.devices[DEV]["attributes"]["r_travel"] == 255, "原值仍入库"

    @pytest.mark.asyncio
    async def test_005_255_is_open_endpoint(self):
        dm = _DM({DEV: {"sn": DEV, "status": "unknown", "attributes": {}}})
        h = _handler(dm)
        data = {"sn": DEV, "attrs": [{"attribute": "r_travel", "value": 255}]}
        await h._handle_ctype_005_inner({"id": 1, "sn": DEV, "data": data}, "005", data)
        assert dm.calls[-1][1] == "open"

    def test_cover_uncalibrated_falls_back_to_100(self):
        from custom_components.window_controller_gateway.cover import WindowControllerCover
        cover = WindowControllerCover(
            hass=None, device_manager=_DM(
                {"500200000001": {"status": "open",
                                  "attributes": {"r_travel": 255},
                                  "last_update": 0}}),
            mqtt_handler=None, gateway_sn=GW, device_sn="500200000001",
            device_name="窗")
        assert cover.is_closed is False
        assert cover.current_cover_position == 100, \
            "未校准+open ⇒ 起点端点 100（e2e ha_e2e_driver.py:349-353 钉住）"


# ==================== Q-02：发现代理不被坏载荷杀死 ====================

class _FakeProc:
    last_kwargs = None

    def __init__(self, chunks):
        self.stdout = _FakeStdout(chunks)
        self._rc = 1

    def wait(self):
        return self._rc

    def poll(self):
        return self._rc


class _FakeStdout:
    def __init__(self, chunks):
        self._chunks = list(chunks)

    def readline(self, limit=-1):
        if not self._chunks:
            return b""
        return self._chunks.pop(0)


def _proxy(monkeypatch, chunks):
    seen = []
    p = gdp.DiscoveryProxy(lambda: [], lambda: "created", lambda *a, **k: True,
                           log=lambda *a, **k: None)
    p.handle_line = seen.append

    def fake_popen(argv, **kwargs):
        _FakeProc.last_kwargs = kwargs
        return _FakeProc(chunks)

    monkeypatch.setattr(gdp.subprocess, "Popen", fake_popen)
    p.run_subprocess(["mosquitto_sub"])
    return seen, p


def test_invalid_utf8_and_oversize_lines_do_not_kill_proxy(monkeypatch):
    chunks = [b"ok\n", b"\xff\xfe\n", b"x" * (gdp.MAX_LINE_BYTES + 10),
              b"tail\n", b"after\n"]
    seen, _ = _proxy(monkeypatch, chunks)
    assert seen[0] == "ok\n"
    assert seen[1] == "\ufffd\ufffd\n", "坏字节必须替换解码而不是抛 UnicodeDecodeError"
    assert seen[-1] == "after\n", "超长行必须整行丢弃，后续正常行不受影响"
    assert gdp.MAX_LINE_BYTES == 64 * 1024
    assert _FakeProc.last_kwargs.get("bufsize") == 0
    assert "text" not in _FakeProc.last_kwargs, "二进制有界读行才是真正的内存闸"


# ==================== Q-03：pair 广播如实 ack ====================

class _PairHandler:
    def __init__(self, result=True, exc=None):
        self.gateway_sn = GW
        self.connected = True
        self.result = result
        self.exc = exc
        self.calls = []

    async def send_command(self, sn, command, params=None):
        self.calls.append((sn, command))
        if self.exc:
            raise self.exc
        return self.result


def _server(entries):
    data = {}
    for gw, h in entries.items():
        data[f"e_{gw}"] = {"_setup_complete": True, "gateway_sn": gw,
                           "mqtt_handler": h, "device_manager": _DM()}
    hass = _Hass(data)
    return WsGatewayServer(hass, host="127.0.0.1", port=9001, token="tok12345")


@pytest.mark.asyncio
async def test_pair_broadcast_all_publish_failed_is_honest():
    srv = _server({GW: _PairHandler(result=False)})
    ack = await srv._cmd_pair({"cmd": "pair"})
    assert ack == {"type": "pair_ack", "ok": False,
                   "msg": "no online gateway registered"}


@pytest.mark.asyncio
async def test_pair_broadcast_one_success_is_ok():
    srv = _server({"A": _PairHandler(result=False), "B": _PairHandler(result=True)})
    ack = await srv._cmd_pair({"cmd": "pair"})
    assert ack == {"type": "pair_ack", "ok": True}


@pytest.mark.asyncio
async def test_pair_broadcast_exception_is_honest():
    srv = _server({GW: _PairHandler(exc=RuntimeError("broker down"))})
    ack = await srv._cmd_pair({"cmd": "pair"})
    assert ack["ok"] is False


# ==================== Q-04：徽章不破坏图标按钮 ====================

def _text(path):
    return (ROOT / path).read_text(encoding="utf-8")


def _pkg_text(path):
    return (PKG / path).read_text(encoding="utf-8")


def test_update_badge_keeps_icon_and_uses_class():
    js = _text("www/js/huijian.js")
    css = _text("www/css/huijian.css")
    seg = js.split("function renderUpdateBadge", 1)[1].split("// 静默自动检查", 1)[0]
    assert "textContent" not in seg, "写 textContent 会删掉 icon-btn 里的 SVG"
    assert "classList.toggle('has-update'" in seg
    assert ".icon-btn.has-update::after" in css


def test_scroll_pause_targets_real_decor_container():
    css = _text("www/css/huijian.css")
    assert "body.is-scrolling .star-bg" in css
    assert "body.is-scrolling .sky" not in css, ".sky 容器不存在（旧选择器恒不命中）"


# ==================== Q-05：去重命中补 ACK ====================

@pytest.mark.asyncio
async def test_dedup_hit_reacks_gateway_initiated_only():
    h = _handler()
    acks = []

    async def fake_ack(ctype, payload):
        acks.append((ctype, payload))

    h._send_ack = fake_ack
    h._processed_messages["002_9_" + GW] = 100.0
    ran = []

    async def body():
        ran.append(1)

    await h._dispatch_with_dedup(body(), "002_9_" + GW, 101.0,
                                 ack_ctype="002", ack_payload={"id": 9})
    assert ran == [], "重复消息不得二次执行副作用"
    assert acks == [("002", {"id": 9})], "002 去重命中必须补 ACK"

    acks.clear()
    h._processed_messages["004_9_" + GW] = 100.0

    async def body2():
        ran.append(2)

    await h._dispatch_with_dedup(body2(), "004_9_" + GW, 101.0,
                                 ack_ctype="004", ack_payload={"id": 9})
    assert acks == [], "004 是 HA 主动命令的回复，绝不回 ACK"


# ==================== Q-06：缺参拒绝下发 ====================

@pytest.mark.asyncio
async def test_missing_position_rejected():
    dm = _DM({DEV: {"sn": DEV, "status": "closed", "attributes": {}}})
    h = _handler(dm)  # 未连接也无妨：控制命令不查 connected
    assert await h.send_command(DEV, "set_position") is False


@pytest.mark.asyncio
async def test_missing_speed_rejected():
    dm = _DM({DEV: {"sn": DEV, "status": "closed", "attributes": {}}})
    h = _handler(dm)
    assert await h.send_command(DEV, "set_speed") is False


# ==================== Q-07：异网关分支不再跨线程读 HA 内部表 ====================

def test_foreign_branch_is_dispatched_not_inline():
    src = _pkg_text("mqtt_handler/_protocol.py")
    seg = src.split("def handle_gateway_response", 1)[1]
    seg = seg.split("# 订阅网关响应主题", 1)[0]
    seg = re.sub(r"#.*", "", seg)  # 注释里提到旧实现不算违规
    assert "entry_state_for_sn" not in seg, "Executor 线程不得直接读 config_entries"
    assert "async_progress" not in seg, "Executor 线程不得直接遍历 flow._progress"
    assert "_handle_foreign_gateway_report" in seg
    assert "_schedule_async_task" in seg


# ==================== Q-08：reload 窗口回上一份完整快照 ====================

class _CE:
    def __init__(self, entries):
        self._entries = entries

    def async_entries(self, domain):
        return list(self._entries)


def _snapshot_server(entries_data, ce_entries):
    hass = _Hass({})
    hass.config_entries = _CE(ce_entries)
    srv = WsGatewayServer(hass, host="127.0.0.1", port=9001, token="tok12345")
    srv._entries_data = lambda: entries_data
    return srv


def test_partial_entries_serve_last_good_snapshot():
    good = {"type": "gateway_list",
            "gateways": [{"sn": GW, "online": True}]}
    srv = _snapshot_server([], [SimpleNamespace(data={CONF_GATEWAY_SN: GW},
                                               disabled_by=None)])
    srv._last_good_gateways = good
    assert srv._gateway_list_payload() == good, "reload 窗口内必须回上一份完整快照"
    dev_good = {"type": "device_list", "devices": [{"sn": DEV}]}
    srv._last_good_devices = dev_good
    assert srv._device_list_payload() == dev_good


def test_all_gateways_deleted_does_not_serve_stale_snapshot():
    srv = _snapshot_server([], [])
    srv._last_good_gateways = {"type": "gateway_list",
                               "gateways": [{"sn": GW, "online": True}]}
    assert srv._gateway_list_payload() == {"type": "gateway_list", "gateways": []}, \
        "条目真删完（期望数 0）必须如实回空，不能拿旧快照续命"


# ==================== Q-09：reload 不停 hub 长连 ====================

class _Hub:
    def __init__(self):
        self.managers = None
        self.base = "https://hub.example"
        self.install_key = "k"

    def attach_managers(self, managers):
        self.managers = list(managers)


@pytest.mark.asyncio
async def test_hub_kept_alive_while_entry_reloads(monkeypatch):
    hub = _Hub()
    entry = SimpleNamespace(data={CONF_GATEWAY_SN: GW}, disabled_by=None,
                            options={}, entry_id="e1")
    hass = _Hass({pkg.HUB_DATA_KEY: hub})
    hass.config_entries = _CE([entry])
    stopped = []

    async def fake_stop(h, from_stop=False):
        stopped.append(from_stop)

    monkeypatch.setattr(pkg, "_hub_managers", lambda h: [])
    monkeypatch.setattr(pkg, "async_stop_hub_client", fake_stop)
    await pkg.async_ensure_hub_client(hass)
    assert stopped == [], "config entry 还在（reload 中）不得停长连"
    assert hub.managers == [], "空 manager 集合只做 attach，等 setup 补挂"


@pytest.mark.asyncio
async def test_hub_stops_when_all_entries_removed(monkeypatch):
    hub = _Hub()
    hass = _Hass({pkg.HUB_DATA_KEY: hub})
    hass.config_entries = _CE([])
    stopped = []

    async def fake_stop(h, from_stop=False):
        stopped.append(from_stop)

    monkeypatch.setattr(pkg, "_hub_managers", lambda h: [])
    monkeypatch.setattr(pkg, "async_stop_hub_client", fake_stop)
    await pkg.async_ensure_hub_client(hass)
    assert stopped == [False], "条目真删完必须收长连"


# ==================== Q-10：禁用等待条目不再谎报"耳朵就位" ====================

def test_abort_with_disabled_awaiting_entry_is_blocked(monkeypatch):
    calls = {"n": 0}

    def fake_api(path, method="GET", body=None):
        calls["n"] += 1
        if calls["n"] == 1:
            return {"flow_id": "f1"}
        return {"type": "abort", "reason": "already_configured"}

    monkeypatch.setattr(gdp, "ha_api", fake_api)
    monkeypatch.setattr(gdp, "list_entries_impl", lambda: [
        {"domain": DOMAIN, "state": "not_loaded", "data": {},
         "disabled_by": "user"}])
    assert gdp.create_ears_impl() == "blocked"

    # 加载中/重试中的等待条目不是阻塞：它是耳朵，只是还没 loaded
    monkeypatch.setattr(gdp, "list_entries_impl", lambda: [
        {"domain": DOMAIN, "state": "setup_retry", "data": {}}])
    assert gdp.create_ears_impl() == "exists"

    monkeypatch.setattr(gdp, "list_entries_impl", lambda: [
        {"domain": DOMAIN, "state": "loaded", "data": {}}])
    assert gdp.create_ears_impl() == "exists"


# ==================== Q-14：HA 删除子设备后记入删除名单 ====================

def _bare_dm():
    dm = object.__new__(WindowControllerDeviceManager)
    dm.hass = _Hass({DEVICE_TO_GATEWAY_MAPPING: {DEV: GW},
                     GLOBAL_MANUALLY_REMOVED_DEVICES: set()})
    dm.gateway_sn = GW
    dm.devices = {DEV: {"sn": DEV}}
    dm._manually_removed_devices = dm.hass.data[DOMAIN][GLOBAL_MANUALLY_REMOVED_DEVICES]
    dm._device_id_to_sn = {"dev-uuid": DEV}
    dm._closed = False
    dm._saved = []
    dm._save_manually_removed_devices = lambda: dm._saved.append("removed")
    dm._save_device_to_gateway_mapping = lambda: dm._saved.append("mapping")
    return dm


def test_registry_remove_forgets_device():
    dm = _bare_dm()
    dm._on_device_registry_updated(
        SimpleNamespace(data={"action": "remove", "device_id": "dev-uuid"}))
    assert DEV in dm._manually_removed_devices
    assert DEV not in dm.devices
    assert DEV not in dm.hass.data[DOMAIN][DEVICE_TO_GATEWAY_MAPPING]
    assert "removed" in dm._saved


def test_registry_remove_ignored_after_cleanup():
    dm = _bare_dm()
    dm._closed = True
    dm._on_device_registry_updated(
        SimpleNamespace(data={"action": "remove", "device_id": "dev-uuid"}))
    assert DEV in dm.devices, "条目卸载期的注册表删除不得记成用户删除"


# ==================== Q-21：/devices 只为目标设备构造实体视图 ====================

def test_attach_entity_views_only_for_targets(monkeypatch):
    import custom_components.window_controller_gateway.api as api
    seen = []

    def fake_view(hass, entity_entry):
        seen.append(entity_entry.entity_id)
        return {"entity_id": entity_entry.entity_id}

    monkeypatch.setattr(api, "_entity_view", fake_view)

    class _ER:
        entities = {
            "e1": SimpleNamespace(device_id="d1", entity_id="cover.1"),
            "e2": SimpleNamespace(device_id="d2", entity_id="cover.2"),
        }

    devices = [{"id": "d1"}]
    api._attach_entity_views(None, _ER(), devices)
    assert seen == ["cover.1"], "非目标设备的实体不得被取 state/拷贝属性"
    assert devices[0]["entities"] == [{"entity_id": "cover.1"}]


# ==================== 文档/守卫漂移 ====================

def test_docs_and_guards_synced():
    assert "最多 8 个并发连接" in (ROOT / "README.md").read_text(encoding="utf-8")
    arch = (ROOT / "ARCHITECTURE.md").read_text(encoding="utf-8")
    assert "listen 0.0.0.0，仅放行 127.0.0.1" in arch
    svc = _pkg_text("services.yaml")
    assert "不是纯只读检查" in svc
    zh = _pkg_text("translations/zh-CN.json")
    assert "兼容性保留的空操作" in zh
    r8 = (HERE / "test_audit_round8.py").read_text(encoding="utf-8")
    assert '"js/qr.js"' in r8


def test_proxy_backoff_is_bounded():
    runsh = (ROOT / "run.sh").read_text(encoding="utf-8")
    seg = runsh.split("PROXY_RETRY=0", 1)[1].split("done", 1)[0]
    assert "PROXY_BACKOFF" in seg and 'sleep "${PROXY_BACKOFF}"' in seg
    assert "600" in seg, "退避必须封顶 600s（旧实现恒定 5s 刷屏）"
