"""v2.3.9：独立复核 v2.3.8 后修掉的四组真缺陷。

来源（2026-12-17 审计本会话）：

1. **控制后状态回弹**——`async_control` 在下发服务**之前**先 `build_snapshot`
   做准入校验，这份「控制前」快照被写进 20s 缓存；服务又是非阻塞的，于是
   紧接着的 `get_home` 读到旧值，界面先翻对又被顶回去，要等 60s 心跳才纠正。
   `clear_cache()` 早就写好了，但**全仓没有调用方**。
2. **Web 面板对新类型是空白卡**——`haDeviceCard` 只认 light/climate/media/
   sensor/keypad/voice，新七类的 body 恒为空；而 `renderHaDevices` 是全量渲染。
   （JS 侧改动由 `tests/test_v239_web_render.py` 的锚点断言钉住。）
3. **多回路设备只出第一路**——`_ha_first(entities, domain)` 取第一个实体，
   三键墙面板/双路插座/双开窗帘的其余回路在载荷里根本不存在。
4. **新类型吃掉读数 / 感应器离线谎报「正常」/ 加湿器等域完全不可见**。

另外钉住 v2.3.9 新增的三件事：控制成功后主动推一帧 home_snapshot、
switch/binary_sensor 的顺带读数、只读兜底类型 other。
"""
import asyncio

from types import SimpleNamespace

from custom_components.window_controller_gateway import api as api_mod
from custom_components.window_controller_gateway import ha_overview as ho_mod
from custom_components.window_controller_gateway import ha_bridge
from custom_components.window_controller_gateway.ws_gateway import (
    BUSINESS_CMDS,
    WsGatewayServer,
)


# ── 通用假件（与 test_v238_device_types 同风格，独立一份免得互相牵连） ──

class _AreaReg:
    def __init__(self, areas=None):
        self.areas = dict(areas or {})

    def async_get_area(self, area_id):
        return self.areas.get(area_id)


class _State:
    def __init__(self, entity_id, state, attributes=None):
        self.entity_id = entity_id
        self.state = state
        self.attributes = attributes or {}


class _States:
    def __init__(self, states):
        self._states = {s.entity_id: s for s in states}

    def get(self, entity_id):
        return self._states.get(entity_id)

    def async_all(self):
        return list(self._states.values())


def _device(name="设备"):
    return SimpleNamespace(
        id="d-1", name=name, name_by_user=None, area_id=None,
        manufacturer="", model="", entry_type=None, disabled_by=None,
        via_device_id=None, identifiers=[],
    )


def _entity(entity_id, platform="demo", device_id="d-1"):
    return SimpleNamespace(
        entity_id=entity_id, domain=entity_id.split(".", 1)[0],
        device_id=device_id, platform=platform, disabled_by=None,
        entity_category=None, unique_id=entity_id,
    )


def _hass(states, platform="demo"):
    return SimpleNamespace(states=_States(states), data={}), [
        _entity(s.entity_id, platform) for s in states
    ]


def _payload(states, platform="demo", device=None):
    hass, entities = _hass(states, platform)
    kind = api_mod._ha_primary_type(hass, entities)
    if kind is None:
        return None
    return api_mod._ha_device_payload(
        hass, device or _device(), entities, kind, _AreaReg())


class _FakeServices:
    def __init__(self):
        self.calls = []
        self.boom = None

    async def async_call(self, domain, service, data, blocking=False):
        if self.boom is not None:
            raise self.boom
        self.calls.append((domain, service, dict(data), blocking))


class _FakeHass:
    """最小 hass：states/services/bus/data 四件套（bus 可关掉测降级）。"""

    def __init__(self, with_bus=True):
        self.data = {}
        self.services = _FakeServices()
        self.config_entries = SimpleNamespace(async_entries=lambda domain: [])
        if with_bus:
            self.bus = SimpleNamespace(async_listen=self._listen)
        self.listeners = []

    def _listen(self, event_type, callback):
        self.listeners.append((event_type, callback))

        def _unsub():
            self.listeners = [item for item in self.listeners if item[1] is not callback]

        return _unsub

    def async_create_task(self, coro):
        return asyncio.ensure_future(coro)

    def fire_state_changed(self, entity_id):
        for event_type, callback in list(self.listeners):
            if event_type == "state_changed":
                callback(SimpleNamespace(data={"entity_id": entity_id}))


SNAPSHOT = {
    "devices": [
        {"id": "light.a", "entity_id": "light.a", "domain": "light", "on": True},
        {"id": "switch.b", "entity_id": "switch.b", "domain": "switch", "on": False},
    ],
    "scenes": [{"id": "scene.x", "kind": "scene"}],
    "areas": [],
}


# ══════════════════ 1. 控制后的缓存失效 ══════════════════

class TestCacheInvalidation:
    def _patch(self, monkeypatch, snapshot=None):
        monkeypatch.setattr(
            ha_bridge, "build_snapshot",
            lambda hass, now=None: dict(snapshot or SNAPSHOT))

    def test_control_invalidates_snapshot_cache(self, monkeypatch):
        """金标红：控制成功却不作废缓存 ⇒ 下一次 get_home 仍是控制前状态。"""
        self._patch(monkeypatch)
        cleared = []
        monkeypatch.setattr(ha_bridge, "clear_cache", lambda hass=None: cleared.append(hass))
        monkeypatch.setattr(ha_bridge, "_await_state_settled",
                            _async_return(False))
        hass = _FakeHass()
        ok, err = asyncio.run(ha_bridge.async_control(hass, "light.a", "on"))
        assert ok is True and err == ""
        assert cleared == [hass], "控制成功后必须作废这份控制前快照"

    def test_failed_control_does_not_invalidate(self, monkeypatch):
        self._patch(monkeypatch)
        cleared = []
        monkeypatch.setattr(ha_bridge, "clear_cache", lambda hass=None: cleared.append(hass))
        hass = _FakeHass()
        ok, err = asyncio.run(ha_bridge.async_control(hass, "lock.nope", "unlock"))
        assert ok is False and err == "device unavailable"
        assert cleared == [], "没下发成功的命令不该让缓存在这里失效"

    def test_success_waits_for_state_to_settle(self, monkeypatch):
        """命令下发（非阻塞）后要等 state_changed，再作废缓存。"""
        self._patch(monkeypatch)
        waited = []

        async def fake_settle(hass, entity_id, timeout, **kwargs):
            waited.append((entity_id, timeout))
            return True

        monkeypatch.setattr(ha_bridge, "_await_state_settled", fake_settle)
        monkeypatch.setattr(ha_bridge, "clear_cache", lambda hass=None: None)
        hass = _FakeHass()
        ok, _ = asyncio.run(ha_bridge.async_control(hass, "light.a", "on"))
        assert ok is True
        assert waited == [("light.a", ha_bridge.STATE_SETTLE_TIMEOUT)]

    def test_scene_does_not_wait_for_state(self, monkeypatch):
        """scene/script/button 没有开关语义：不许白等 1.5s 把回执拖慢。"""
        self._patch(monkeypatch)
        waited = []

        async def fake_settle(hass, entity_id, timeout):
            waited.append(entity_id)
            return False

        monkeypatch.setattr(ha_bridge, "_await_state_settled", fake_settle)
        monkeypatch.setattr(ha_bridge, "clear_cache", lambda hass=None: None)
        hass = _FakeHass()
        ok, _ = asyncio.run(ha_bridge.async_control(hass, "scene.x", "press"))
        assert ok is True
        assert waited == [], "scene 不该进等待路径"

    def test_settle_returns_true_when_event_fires(self, monkeypatch):
        """真等到 state_changed 就立刻返回 True（不是干等到超时）。"""
        hass = _FakeHass()
        monkeypatch.setattr(ha_bridge, "STATE_SETTLE_TIMEOUT", 1.0)

        async def driver():
            task = asyncio.ensure_future(
                ha_bridge._await_state_settled(hass, "light.a", 1.0))
            await asyncio.sleep(0)
            hass.fire_state_changed("light.a")
            return await task

        assert asyncio.run(driver()) is True

    def test_settle_times_out_without_event(self, monkeypatch):
        hass = _FakeHass()
        started = asyncio.run(ha_bridge._await_state_settled(hass, "light.a", 0.05))
        assert started is False

    def test_settle_degrades_without_bus(self):
        """裁剪过的 hass 没有 bus：按未收敛处理，绝不许抛。"""
        hass = _FakeHass(with_bus=False)
        assert asyncio.run(ha_bridge._await_state_settled(hass, "light.a", 0.05)) is False

    def test_end_to_end_stale_read_is_gone(self, monkeypatch):
        """金标：控制前构建的那份缓存不许被下一次 get_home 读到。

        序列 = 真实链路：① get_home 构建并缓存（此时灯是关的）→ ② 用户点开灯、
        底层状态翻转 → ③ async_control 下发（会再碰一次 build_snapshot）→
        ④ 客户端回拉 get_home。修复前 ④ 拿到的是 ① 那份（灯还是关的）；
        修复后 ④ 必须是新值。
        """
        live = {"on": False}

        def fake_overview(hass):
            return {
                "devices": [{"id": "light.a", "entity_id": "light.a",
                             "domain": "light", "on": live["on"]}],
                "scenes": [],
                "areas": [],
            }

        # v2.5.3（审计 C）：ha_bridge.build_snapshot 现从 ha_overview 取构建器
        monkeypatch.setattr(ho_mod, "_build_ha_overview", fake_overview)
        monkeypatch.setattr(ha_bridge, "_await_state_settled", _async_return(False))
        ha_bridge.clear_cache()
        hass = _FakeHass()

        first = ha_bridge.build_snapshot(hass)
        assert first["devices"][0]["on"] is False

        live["on"] = True                      # HA 侧状态已变（用户点了开关）
        assert ha_bridge.build_snapshot(hass)["devices"][0]["on"] is False, \
            "这条断言是在复现缺陷：20s 缓存里还是控制前那份"

        ok, _ = asyncio.run(ha_bridge.async_control(hass, "light.a", "on"))
        assert ok is True

        after = ha_bridge.build_snapshot(hass)
        assert after["devices"][0]["on"] is True, \
            "控制成功后回拉必须拿到新状态（否则界面被顶回旧值）"
        ha_bridge.clear_cache()


def _async_return(value):
    async def _inner(*args, **kwargs):
        return value
    return _inner


# ══════════════════ 2. 控制成功后主动推一帧目录 ══════════════════

class _FakeHandler:
    def __init__(self, sn):
        self.sn = sn
        self.connected = True
        self.last_gateway_report_time = None


class _FakeDM:
    def __init__(self, gateway_sn="GW1"):
        self.devices = {}
        self.gateway_sn = gateway_sn


def _make_server(monkeypatch):
    monkeypatch.setattr(
        ha_bridge, "build_snapshot", lambda hass, now=None: dict(SNAPSHOT))
    data = {"entry_GW1": {
        "_setup_complete": True,
        "gateway_sn": "GW1",
        "mqtt_handler": _FakeHandler("GW1"),
        "device_manager": _FakeDM(),
    }}
    hass = SimpleNamespace(
        data={"window_controller_gateway": data},
        services=_FakeServices(),
        config_entries=SimpleNamespace(async_entries=lambda domain: []),
        async_create_task=lambda coro: asyncio.ensure_future(coro),
    )
    return WsGatewayServer(hass, host="127.0.0.1", port=9999, token="tok")


class TestPushAfterControl:
    def test_new_commands_are_business(self):
        assert {"get_home", "ha_control", "scene_exec"}.issubset(BUSINESS_CMDS)

    def test_control_success_pushes_home_snapshot(self, monkeypatch):
        async def fake_control(hass, entity_id, action, value=None):
            return True, ""

        monkeypatch.setattr(ha_bridge, "async_control", fake_control)
        server = _make_server(monkeypatch)
        pushed = []
        monkeypatch.setattr(server, "_push_home_snapshot", lambda: pushed.append(True))
        out = asyncio.run(server.handle_json_message(
            '{"cmd":"ha_control","entityId":"light.a","action":"on"}'))
        assert out["ok"] is True
        assert pushed == [True], "控制成功后必须推一帧新目录（否则界面等心跳）"

    def test_control_failure_does_not_push(self, monkeypatch):
        async def fake_control(hass, entity_id, action, value=None):
            return False, "control failed"

        monkeypatch.setattr(ha_bridge, "async_control", fake_control)
        server = _make_server(monkeypatch)
        pushed = []
        monkeypatch.setattr(server, "_push_home_snapshot", lambda: pushed.append(True))
        asyncio.run(server.handle_json_message(
            '{"cmd":"ha_control","entityId":"light.a","action":"on"}'))
        assert pushed == []

    def test_scene_exec_success_pushes_home_snapshot(self, monkeypatch):
        async def fake_control(hass, entity_id, action, value=None):
            return True, ""

        monkeypatch.setattr(ha_bridge, "async_control", fake_control)
        server = _make_server(monkeypatch)
        pushed = []
        monkeypatch.setattr(server, "_push_home_snapshot", lambda: pushed.append(True))
        asyncio.run(server.handle_json_message('{"cmd":"scene_exec","id":"scene.x"}'))
        assert pushed == [True]

    def test_push_builds_and_schedules_broadcast(self, monkeypatch):
        server = _make_server(monkeypatch)
        server._clients = {object()}
        server._stopping = False
        captured = {}

        def fake_broadcast(payload):
            # 帧是在「创建协程」时就算好的（body 里不再改），这里同步收下即可
            captured.update(payload)

            async def _noop():
                return None

            return _noop()

        monkeypatch.setattr(server, "_broadcast", fake_broadcast)
        created = []

        class _TaskStub:
            def add_done_callback(self, callback):
                self.callback = callback

        def fake_create(coro):
            created.append(coro)
            coro.close()
            return _TaskStub()

        server.hass.async_create_task = fake_create
        server._push_home_snapshot()
        assert len(created) == 1, "没有把广播排进后台任务"
        assert captured["type"] == "home_snapshot"
        assert captured["devices"] == SNAPSHOT["devices"]

    def test_push_is_noop_without_clients(self, monkeypatch):
        server = _make_server(monkeypatch)
        server._clients = set()
        called = []
        monkeypatch.setattr(server, "_broadcast", lambda payload: called.append(payload))
        server._push_home_snapshot()
        assert called == [], "没有客户端时不该白构建快照"


# ══════════════════ 3. 多回路设备拆卡 ══════════════════

class TestMultiEntitySplit:
    def test_three_gang_panel_becomes_three_cards(self):
        states = [
            _State("switch.p1", "on", {"friendly_name": "左键"}),
            _State("switch.p2", "off", {"friendly_name": "中键"}),
            _State("switch.p3", "on", {"friendly_name": "右键"}),
        ]
        hass, entities = _hass(states)
        device = _device("客厅三键面板")
        primary = api_mod._ha_device_payload(hass, device, entities, "switch", _AreaReg())
        extras = api_mod._ha_multi_entity_payloads(
            hass, device, entities, "switch", _AreaReg(), primary)
        ids = [primary["entity_id"]] + [e["entity_id"] for e in extras]
        assert ids == ["switch.p1", "switch.p2", "switch.p3"]
        assert [e["name"] for e in extras] == ["中键", "右键"], "拆出来的卡要用实体自己的名字"
        assert len({e["id"] for e in extras} | {primary["id"]}) == 3, "卡片 id 必须唯一"

    def test_unnamed_extra_falls_back_to_suffix(self):
        states = [_State("switch.a", "on"), _State("switch.b", "off")]
        hass, entities = _hass(states)
        device = _device("双路插座")
        primary = api_mod._ha_device_payload(hass, device, entities, "switch", _AreaReg())
        extras = api_mod._ha_multi_entity_payloads(
            hass, device, entities, "switch", _AreaReg(), primary)
        assert extras[0]["name"] == "双路插座 2", "同名时要能区分第几路"

    def test_no_split_when_primary_missing(self):
        """主卡都出不来（不可用）就别拆：保持"不可用就不显示"的口径。"""
        states = [_State("switch.a", "on"), _State("switch.b", "off")]
        hass, entities = _hass(states)
        assert api_mod._ha_multi_entity_payloads(
            hass, _device(), entities, "switch", _AreaReg(), None) == []

    def test_single_entity_device_is_unchanged(self):
        states = [_State("cover.c", "open", {"current_position": 30})]
        hass, entities = _hass(states)
        device = _device("书房窗帘")
        primary = api_mod._ha_device_payload(hass, device, entities, "cover", _AreaReg())
        assert api_mod._ha_multi_entity_payloads(
            hass, device, entities, "cover", _AreaReg(), primary) == []

    def test_lights_are_not_split(self):
        """灯/空调/媒体仍按一台设备一张卡：灯组不该被炸成好几张。"""
        assert "light" not in api_mod._HA_MULTI_ENTITY_KINDS
        assert "climate" not in api_mod._HA_MULTI_ENTITY_KINDS
        assert {"switch", "cover", "fan", "lock"} <= set(api_mod._HA_MULTI_ENTITY_KINDS)


# ══════════════════ 4. 读数 / 离线文案 / 只读兜底 ══════════════════

class TestReadingsAndFallback:
    def test_switch_keeps_meter_readings(self):
        """带计量的插座：主卡还是开关，但功率不能丢。"""
        states = [
            _State("switch.plug", "on", {"device_class": "outlet"}),
            _State("sensor.plug_power", "12.4",
                   {"device_class": "power", "unit_of_measurement": "W"}),
        ]
        payload = _payload(states)
        assert payload["domain"] == "switch"
        assert payload["readings"] == [
            {"key": "power", "label": "功率", "value": "12.4", "unit": "W"}
        ], payload["readings"]

    def test_offline_reading_is_skipped(self):
        states = [
            _State("switch.plug", "on", {}),
            _State("sensor.plug_power", "unavailable",
                   {"device_class": "power", "unit_of_measurement": "W"}),
        ]
        assert _payload(states)["readings"] == [], "离线的读数不能当成 0 显示"

    def test_binary_sensor_offline_says_offline_not_normal(self):
        """金标红：水浸/烟感离线时显示"正常"是安全方向上的误报。"""
        states = [_State("binary_sensor.water", "unavailable",
                         {"device_class": "moisture"})]
        payload = _payload(states)
        assert payload["online"] is False
        assert payload["value"] == "离线", payload["value"]
        assert payload["on"] is False

    def test_binary_sensor_online_keeps_human_text(self):
        on = _payload([_State("binary_sensor.door", "on", {"device_class": "door"})])
        off = _payload([_State("binary_sensor.door", "off", {"device_class": "door"})])
        assert (on["kind_label"], on["value"]) == ("门磁", "开")
        assert (off["kind_label"], off["value"]) == ("门磁", "关")

    def test_other_domain_falls_back_to_readonly_card(self):
        """加湿器/扫地机/热水器此前完全不可见；现在至少一张只读卡。"""
        for entity_id, label in (
            ("humidifier.h", "加湿器"),
            ("vacuum.v", "扫地机"),
            ("water_heater.w", "热水器"),
        ):
            hass, entities = _hass([_State(entity_id, "on")])
            assert api_mod._ha_primary_type(hass, entities) == "other"
            payload = _payload([_State(entity_id, "on")])
            assert payload["readonly"] is True
            assert payload["kind_label"] == label
            assert payload["value"] == "on"

    def test_other_kind_has_label_and_order(self):
        assert api_mod._HA_TYPE_LABELS["other"] == "其他设备"
        assert api_mod._HA_TYPE_ORDER["other"] > api_mod._HA_TYPE_ORDER["voice"]

    def test_other_offline_reports_offline(self):
        payload = _payload([_State("vacuum.v", "unavailable")])
        assert payload["value"] == "离线"
