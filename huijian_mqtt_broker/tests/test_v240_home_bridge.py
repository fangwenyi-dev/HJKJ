"""v2.4.0 全屋设备桥（ha_bridge + WS 三帧）回归钉。

这批用例钉的是三件事：
  1. **公开令牌下的控制边界**：只允许操作本轮快照里出现过的 entity，动作只能
     从固定白名单里取 —— 不许把 entity_id + service 透传给 HA。WS 令牌是固件
     内置的公开默认值，边界一破等于把 HA 全量服务调用面开到局域网。
  2. **快照缓存与降级**：`_build_ha_overview` 很重，必须缓；构建炸了不许打穿
     WS 会话，要回上一份缓存或空目录（全屋卡片是增强面）。
  3. **三帧协议面**：get_home / ha_control / scene_exec 的形状与字段。
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from custom_components.window_controller_gateway import ha_bridge
from custom_components.window_controller_gateway.ws_gateway import (
    BUSINESS_CMDS,
    WsGatewayServer,
)


# ---------------------------------------------------------------- 夹具


class FakeServices:
    """记录 hass.services.async_call 的每一次调用。"""

    def __init__(self):
        self.calls = []
        self.boom = None

    async def async_call(self, domain, service, data, blocking=None):  # noqa: A002
        if self.boom:
            raise self.boom
        self.calls.append((domain, service, dict(data), blocking))


class FakeHass:
    def __init__(self):
        self.services = FakeServices()
        self.data = {}

    def async_create_task(self, coro):
        return asyncio.ensure_future(coro)


SNAPSHOT = {
    "devices": [
        {"device_id": "d1", "name": "射灯", "room": "办公室", "domain": "light",
         "id": "light.she_deng", "entity_id": "light.she_deng", "online": True},
        {"device_id": "d2", "name": "会议室空调", "room": "会议室", "domain": "climate",
         "id": "climate.mc9", "entity_id": "climate.mc9", "online": True},
    ],
    "scenes": [
        {"id": "scene.guan_ying", "name": "观影", "kind": "scene", "room": "办公室"},
        {"id": "input_button.da_kai", "name": "打开", "kind": "button", "room": ""},
    ],
    "areas": ["客厅", "办公室"],
}


@pytest.fixture(autouse=True)
def _clean_cache():
    ha_bridge.clear_cache()
    yield
    ha_bridge.clear_cache()


# ---------------------------------------------------------------- 1. 动作白名单


class TestResolveCall:
    def test_light_toggle(self):
        assert ha_bridge.resolve_call("light.a", "toggle", None) == ("light", "toggle", {})

    def test_light_brightness_pct(self):
        assert ha_bridge.resolve_call("light.a", "brightness", 62) == (
            "light", "turn_on", {"brightness_pct": 62})

    def test_light_brightness_zero_means_off(self):
        # 亮度拖到 0 不能下发 brightness_pct=0（HA 会当"最暗"而非"关"）
        assert ha_bridge.resolve_call("light.a", "brightness", 0) == ("light", "turn_off", {})

    def test_light_brightness_clamped(self):
        assert ha_bridge.resolve_call("light.a", "brightness", 300) == (
            "light", "turn_on", {"brightness_pct": 100})

    def test_light_brightness_garbage(self):
        assert ha_bridge.resolve_call("light.a", "brightness", "abc") is None

    def test_climate_temperature(self):
        assert ha_bridge.resolve_call("climate.a", "temperature", 26.5) == (
            "climate", "set_temperature", {"temperature": 26.5})

    def test_climate_temperature_out_of_range(self):
        assert ha_bridge.resolve_call("climate.a", "temperature", 99) is None

    def test_climate_mode_and_fan(self):
        assert ha_bridge.resolve_call("climate.a", "mode", "cool") == (
            "climate", "set_hvac_mode", {"hvac_mode": "cool"})
        assert ha_bridge.resolve_call("climate.a", "fan", "level5") == (
            "climate", "set_fan_mode", {"fan_mode": "level5"})

    def test_media_volume_maps_to_unit_interval(self):
        assert ha_bridge.resolve_call("media_player.a", "volume", 35) == (
            "media_player", "volume_set", {"volume_level": 0.35})

    # ---- v2.3.6：灯/空调/媒体 详情面板新增动作 ----
    def test_light_color_temp_and_effect(self):
        assert ha_bridge.resolve_call("light.a", "color_temp", 2700) == (
            "light", "turn_on", {"color_temp_kelvin": 2700})
        assert ha_bridge.resolve_call("light.a", "color_temp", 500) is None
        assert ha_bridge.resolve_call("light.a", "color_temp", "x") is None
        assert ha_bridge.resolve_call("light.a", "effect", "彩虹") == (
            "light", "turn_on", {"effect": "彩虹"})
        assert ha_bridge.resolve_call("light.a", "effect", "") is None

    def test_climate_swing_and_preset(self):
        assert ha_bridge.resolve_call("climate.a", "swing", "vertical") == (
            "climate", "set_swing_mode", {"swing_mode": "vertical"})
        assert ha_bridge.resolve_call("climate.a", "swing", "") is None
        assert ha_bridge.resolve_call("climate.a", "preset", "eco") == (
            "climate", "set_preset_mode", {"preset_mode": "eco"})
        assert ha_bridge.resolve_call("climate.a", "preset", None) is None

    def test_media_mute_source_shuffle_repeat(self):
        assert ha_bridge.resolve_call("media_player.a", "mute", True) == (
            "media_player", "volume_mute", {"is_volume_muted": True})
        assert ha_bridge.resolve_call("media_player.a", "mute", "false") == (
            "media_player", "volume_mute", {"is_volume_muted": False})
        assert ha_bridge.resolve_call("media_player.a", "mute", "maybe") is None
        assert ha_bridge.resolve_call("media_player.a", "source", "AirPlay") == (
            "media_player", "select_source", {"source": "AirPlay"})
        assert ha_bridge.resolve_call("media_player.a", "source", "") is None
        assert ha_bridge.resolve_call("media_player.a", "shuffle", True) == (
            "media_player", "shuffle_set", {"shuffle": True})
        assert ha_bridge.resolve_call("media_player.a", "shuffle", "no") is None
        assert ha_bridge.resolve_call("media_player.a", "repeat", "all") == (
            "media_player", "repeat_set", {"repeat": "all"})
        assert ha_bridge.resolve_call("media_player.a", "repeat", "loop") is None

    def test_media_prev_next_play_pause_still_present(self):
        assert ha_bridge.resolve_call("media_player.a", "prev", None) == (
            "media_player", "media_previous_track", {})
        assert ha_bridge.resolve_call("media_player.a", "next", None) == (
            "media_player", "media_next_track", {})
        assert ha_bridge.resolve_call("media_player.a", "play", None) == (
            "media_player", "media_play", {})
        assert ha_bridge.resolve_call("media_player.a", "pause", None) == (
            "media_player", "media_pause", {})

    def test_cover_position(self):
        assert ha_bridge.resolve_call("cover.a", "position", 55) == (
            "cover", "set_cover_position", {"position": 55})

    def test_scene_press(self):
        assert ha_bridge.resolve_call("scene.a", "press", None) == ("scene", "turn_on", {})
        assert ha_bridge.resolve_call("input_button.a", "press", None) == (
            "input_button", "press", {})

    def test_unknown_domain_action_and_malformed(self):
        assert ha_bridge.resolve_call("camera.a", "on", None) is None
        assert ha_bridge.resolve_call("light.a", "explode", None) is None
        assert ha_bridge.resolve_call("light", "on", None) is None
        assert ha_bridge.resolve_call("light.a", "", None) is None
        assert ha_bridge.resolve_call("", "on", None) is None


# ---------------------------------------------------------------- 2. 快照缓存


class TestSnapshot:
    def test_cache_hits_once_within_ttl(self, monkeypatch):
        calls = []

        def fake_build(hass):
            calls.append(1)
            return dict(SNAPSHOT)

        # v2.5.3（审计 C）：build_snapshot 已改从 ha_overview 取构建器
        import custom_components.window_controller_gateway.ha_overview as ho_mod
        monkeypatch.setattr(ho_mod, "_build_ha_overview", fake_build)

        hass = FakeHass()
        a = ha_bridge.build_snapshot(hass, now=100.0)
        b = ha_bridge.build_snapshot(hass, now=100.0 + ha_bridge.SNAPSHOT_TTL_SECONDS - 1)
        assert len(calls) == 1, "TTL 内不该重复构建（_build_ha_overview 是全表遍历）"
        assert a is b

        c = ha_bridge.build_snapshot(hass, now=100.0 + ha_bridge.SNAPSHOT_TTL_SECONDS + 1)
        assert len(calls) == 2, "TTL 过期应重建"
        assert c is not b

    def test_failure_falls_back_to_empty_and_keeps_session(self, monkeypatch):
        def boom(hass):
            raise RuntimeError("registry exploded")

        import custom_components.window_controller_gateway.ha_overview as ho_mod
        monkeypatch.setattr(ho_mod, "_build_ha_overview", boom)

        out = ha_bridge.build_snapshot(FakeHass(), now=1.0)
        assert out["devices"] == [] and out["scenes"] == [] and out["areas"] == []
        assert out.get("error") == "unavailable"

    def test_failure_after_success_returns_last_good(self, monkeypatch):
        state = {"boom": False}

        def build(hass):
            if state["boom"]:
                raise RuntimeError("later failure")
            return dict(SNAPSHOT)

        import custom_components.window_controller_gateway.ha_overview as ho_mod
        monkeypatch.setattr(ho_mod, "_build_ha_overview", build)

        hass = FakeHass()
        ha_bridge.build_snapshot(hass, now=1.0)
        state["boom"] = True
        out = ha_bridge.build_snapshot(hass, now=1.0 + ha_bridge.SNAPSHOT_TTL_SECONDS + 1)
        assert out["devices"], "重建失败应回上一份完整缓存，而不是把设备全清空"

    def test_allowed_entities_from_devices_and_scenes(self):
        allowed = ha_bridge.allowed_entities(SNAPSHOT)
        assert "light.she_deng" in allowed
        assert "climate.mc9" in allowed
        assert "scene.guan_ying" in allowed
        assert "input_button.da_kai" in allowed
        assert "lock.front_door" not in allowed


# ---------------------------------------------------------------- 3. 控制边界


class TestAsyncControl:
    def _patch_snapshot(self, monkeypatch, snapshot=SNAPSHOT):
        monkeypatch.setattr(ha_bridge, "build_snapshot", lambda hass, now=None: snapshot)

    def test_rejects_entity_outside_snapshot(self, monkeypatch):
        self._patch_snapshot(monkeypatch)
        hass = FakeHass()
        ok, err = asyncio.run(ha_bridge.async_control(hass, "lock.front_door", "unlock"))
        assert ok is False and err == "device unavailable"
        assert hass.services.calls == [], "不在快照里的实体绝不许下发服务调用"

    def test_light_on_calls_service(self, monkeypatch):
        self._patch_snapshot(monkeypatch)
        hass = FakeHass()
        ok, err = asyncio.run(ha_bridge.async_control(hass, "light.she_deng", "on"))
        assert ok is True and err == ""
        assert hass.services.calls == [("light", "turn_on", {"entity_id": "light.she_deng"}, True)], \
            "v3.0.4：必须 blocking=True 才能把服务 handler 的校验/执行失败带回回执"

    def test_brightness_passes_pct(self, monkeypatch):
        self._patch_snapshot(monkeypatch)
        hass = FakeHass()
        ok, _ = asyncio.run(ha_bridge.async_control(hass, "light.she_deng", "brightness", 62))
        assert ok is True
        assert hass.services.calls[0][2] == {"brightness_pct": 62, "entity_id": "light.she_deng"}

    def test_unsupported_action_is_rejected(self, monkeypatch):
        self._patch_snapshot(monkeypatch)
        hass = FakeHass()
        ok, err = asyncio.run(ha_bridge.async_control(hass, "light.she_deng", "self_destruct"))
        assert ok is False and err == "unsupported action"
        assert hass.services.calls == []

    def test_service_exception_is_reported_not_raised(self, monkeypatch):
        self._patch_snapshot(monkeypatch)
        hass = FakeHass()
        hass.services.boom = RuntimeError("service blew up")
        ok, err = asyncio.run(ha_bridge.async_control(hass, "light.she_deng", "on"))
        assert ok is False and err == "control failed"

    def test_scene_press(self, monkeypatch):
        self._patch_snapshot(monkeypatch)
        hass = FakeHass()
        ok, _ = asyncio.run(ha_bridge.async_control(hass, "scene.guan_ying", "press"))
        assert ok is True
        assert hass.services.calls[0][:2] == ("scene", "turn_on")


# ---------------------------------------------------------------- 4. WS 三帧


class FakeHandler:
    def __init__(self, sn, connected=True, report_age=10):
        import time as _t

        self.sn = sn
        self.connected = connected
        self.last_gateway_report_time = None if report_age is None else _t.monotonic() - report_age


class FakeDM:
    def __init__(self, devices=None, gateway_sn="GW1"):
        self.devices = devices or {}
        self.gateway_sn = gateway_sn


def make_server(entries=None, hass=None):
    if hass is None:
        data = {}
        for gw, (h, dm) in (entries or {}).items():
            data[f"entry_{gw}"] = {
                "_setup_complete": True,
                "gateway_sn": gw,
                "mqtt_handler": h,
                "device_manager": dm,
            }
        hass = SimpleNamespace(
            data={"window_controller_gateway": data},
            services=FakeServices(),
            config_entries=SimpleNamespace(async_entries=lambda domain: []),
            async_create_task=lambda coro: asyncio.ensure_future(coro),
        )
    return WsGatewayServer(hass, host="127.0.0.1", port=9999, token="tok")


class TestWsFrames:
    def test_commands_are_business(self):
        for cmd in ("get_home", "ha_control", "scene_exec"):
            assert cmd in BUSINESS_CMDS

    def test_get_home_shape(self, monkeypatch):
        monkeypatch.setattr(ha_bridge, "build_snapshot", lambda hass, now=None: dict(SNAPSHOT))
        s = make_server(entries={"GW1": (FakeHandler("GW1"), FakeDM(gateway_sn="GW1"))})
        out = asyncio.run(s.handle_json_message('{"cmd":"get_home"}'))
        assert out["type"] == "home_snapshot"
        assert out["devices"] == SNAPSHOT["devices"]
        assert out["scenes"] == SNAPSHOT["scenes"]
        assert out["areas"] == SNAPSHOT["areas"]
        assert isinstance(out["ts"], int) and out["ts"] > 0
        assert "error" not in out

    def test_get_home_degrades_with_error_flag(self, monkeypatch):
        # v2.5.5（审计 G-1）：unavailable 快照不得包成空 home_snapshot 下发
        # （客户端会按整份目录替换→清空全屋面板）。
        # v2.5.7：改为**静默不发**——错误帧会让小程序 60s 心跳每次都弹
        # 「网关错误（home unavailable）」（lanErrorText 没有该码）。
        # 真·空房子（无 error）仍走 home_snapshot 空目录。
        monkeypatch.setattr(ha_bridge, "build_snapshot",
                            lambda hass, now=None: ha_bridge.empty_snapshot("unavailable"))
        s = make_server(entries={"GW1": (FakeHandler("GW1"), FakeDM(gateway_sn="GW1"))})
        out = asyncio.run(s.handle_json_message('{"cmd":"get_home"}'))
        assert out is None, "unavailable 必须静默不回帧（错误帧会在心跳上反复弹 toast）"
        assert "devices" not in (out or {}), "unavailable 不得包装成空 home_snapshot"

    def test_ha_control_ok(self, monkeypatch):
        async def fake_control(hass, entity_id, action, value=None):
            return True, ""

        monkeypatch.setattr(ha_bridge, "async_control", fake_control)
        s = make_server(entries={"GW1": (FakeHandler("GW1"), FakeDM(gateway_sn="GW1"))})
        out = asyncio.run(s.handle_json_message(
            '{"cmd":"ha_control","entityId":"light.a","action":"toggle"}'))
        assert out == {"type": "ha_ack", "ok": True, "entityId": "light.a"}

    def test_ha_control_failure_carries_msg(self, monkeypatch):
        async def fake_control(hass, entity_id, action, value=None):
            return False, "device unavailable"

        monkeypatch.setattr(ha_bridge, "async_control", fake_control)
        s = make_server(entries={"GW1": (FakeHandler("GW1"), FakeDM(gateway_sn="GW1"))})
        out = asyncio.run(s.handle_json_message(
            '{"cmd":"ha_control","entityId":"lock.x","action":"unlock"}'))
        assert out["ok"] is False and out["msg"] == "device unavailable"

    def test_ha_control_missing_fields(self):
        s = make_server(entries={"GW1": (FakeHandler("GW1"), FakeDM(gateway_sn="GW1"))})
        out = asyncio.run(s.handle_json_message('{"cmd":"ha_control","entityId":"light.a"}'))
        assert out == {"type": "ha_ack", "ok": False, "msg": "missing fields",
                       "entityId": "light.a"}

    def test_scene_exec_ok(self, monkeypatch):
        async def fake_control(hass, entity_id, action, value=None):
            return True, ""

        monkeypatch.setattr(ha_bridge, "async_control", fake_control)
        s = make_server(entries={"GW1": (FakeHandler("GW1"), FakeDM(gateway_sn="GW1"))})
        out = asyncio.run(s.handle_json_message('{"cmd":"scene_exec","id":"scene.guan_ying"}'))
        assert out == {"type": "scene_ack", "ok": True, "id": "scene.guan_ying"}

    def test_scene_exec_missing_id(self):
        s = make_server(entries={"GW1": (FakeHandler("GW1"), FakeDM(gateway_sn="GW1"))})
        out = asyncio.run(s.handle_json_message('{"cmd":"scene_exec"}'))
        assert out["ok"] is False and out["msg"] == "missing fields"

    def test_gateway_name_falls_back_when_no_registry(self):
        s = make_server(entries={"GW1": (FakeHandler("GW1"), FakeDM(gateway_sn="GW1"))})
        out = asyncio.run(s.handle_json_message('{"cmd":"get_gateways"}'))
        assert out["gateways"][0]["name"] == "网关 GW1"

    def test_gateway_name_prefers_entry_name(self):
        hass = SimpleNamespace(
            data={"window_controller_gateway": {
                "entry_GW1": {"_setup_complete": True, "gateway_sn": "GW1",
                              "mqtt_handler": FakeHandler("GW1"),
                              "device_manager": FakeDM(gateway_sn="GW1"),
                              "gateway_name": "展厅网关"}}},
            services=FakeServices(),
            config_entries=SimpleNamespace(async_entries=lambda domain: []),
            async_create_task=lambda coro: asyncio.ensure_future(coro),
        )
        s = WsGatewayServer(hass, host="127.0.0.1", port=9999, token="tok")
        out = asyncio.run(s.handle_json_message('{"cmd":"get_gateways"}'))
        assert out["gateways"][0]["name"] == "展厅网关"


class TestRealImportPath:
    """真跑一次 build_snapshot 的**真实**调用链：证明 from .api import 不炸。

    其余用例都 monkeypatch 掉了 _build_ha_overview，等于绕过了这条导入线；
    而循环导入/模块改名正是最容易在集成装载时才炸的一类问题，必须有一条
    用例真正走一次（测试替身缺注册表 → 内部抛异常 → 按约定降级为空目录）。
    """

    def test_real_build_degrades_on_fake_hass(self):
        out = ha_bridge.build_snapshot(FakeHass(), now=1.0)
        assert isinstance(out, dict)
        assert set(["devices", "scenes", "areas"]).issubset(set(out.keys()))
        # 替身没有任何 HA 注册表 ⇒ 必然降级，但**不许抛**
        assert out.get("error") == "unavailable"

class TestGatewayNameChain:
    """网关名与 Web 面板同一字段。

    真机踩到：Web 显示「展厅网关」、小程序显示「网关 123f」——因为我第一版取值链
    只查了 HA 设备注册表与 options.gateway_name，漏了用户真正会改的那个名字
    （集成条目 entry.title），而那正是 Web 面板用的字段。
    """

    def _server(self):
        from custom_components.window_controller_gateway.ws_gateway import WsGatewayServer

        srv = object.__new__(WsGatewayServer)
        srv.hass = SimpleNamespace()
        return srv

    def _data(self, title=None, gateway_name=None, dev_name=None):
        entry = SimpleNamespace(entry_id="e1", title=title) if title is not None else None
        manager = SimpleNamespace(entry=entry)
        return {"device_manager": manager, "gateway_name": gateway_name}, entry, dev_name

    def test_entry_title_beats_device_registry(self, monkeypatch):
        """条目名优先于设备注册表名——与 Web 面板同一口径。

        反过来说也行，但两处必须一致：Web（huijian.js:1154）只认 entry.title，
        所以小程序这边让别的字段盖住它，就必然出现"Web 叫展厅网关、小程序叫别的"。
        """
        srv = self._server()
        data, _entry, _ = self._data(title="展厅网关")
        fake_dev = SimpleNamespace(name_by_user="慧尖网关 123f", name="慧尖网关 123f")
        monkeypatch.setattr(
            "custom_components.window_controller_gateway.ws_gateway.get_device_by_sn",
            lambda *a, **k: fake_dev, raising=False)
        assert srv._gateway_display_name("10012250123f", data) == "展厅网关"

    def test_entry_title_wins_over_sn_tail(self, monkeypatch):
        srv = self._server()
        data, _entry, _ = self._data(title="展厅网关")
        monkeypatch.setattr(
            "custom_components.window_controller_gateway.ws_gateway.dr", None, raising=False)
        got = srv._gateway_display_name("10012250123f", data)
        assert got == "展厅网关", "用户改了集成条目名，小程序应显示同一个名字"

    def test_generic_title_falls_back_to_sn_tail(self, monkeypatch):
        """没起名时所有条目都叫「慧尖网关」——照搬会让两台网关同名。"""
        srv = self._server()
        data, _entry, _ = self._data(title="慧尖网关")
        got = srv._gateway_display_name("10012250123f", data)
        assert got == "网关 123f", "通用标题不该盖掉 SN 尾4（否则两台网关显示成同一个名字）"

    def test_options_gateway_name_is_last_resort(self):
        srv = self._server()
        data, _entry, _ = self._data(title="慧尖网关", gateway_name="后门网关")
        assert srv._gateway_display_name("10012250123f", data) == "后门网关"

    def test_missing_everything(self):
        srv = self._server()
        data, _entry, _ = self._data()
        assert srv._gateway_display_name("10012250123f", data) == "网关 123f"
