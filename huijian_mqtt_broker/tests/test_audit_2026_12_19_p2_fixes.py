"""2026-12-19 后端审计 P2/P3 批（L2-L10 / C 抽取）回归。

L2 _bg_tasks 完成自摘；L3 停机后不再新建 ClientSession；L4 hub 后台协程异常留痕；
L5 去重分发支持工厂（_closing 时不预构造内层协程）；L6 设备编号按既有最大值续；
L7 纯空白 WS 令牌不再静默关闭认证；L8 unignore 未命中给幂等成功回执；
L9 overview 对非 list 的列表型属性容错；L10 expired 网关条目补 name 键。
另有一条 ha_overview 抽取后的纯模块导入/旧 api re-export 兼容性钉。
"""
import asyncio
from types import SimpleNamespace

import pytest

from custom_components.window_controller_gateway import (
    api, const as c, device_manager as dm_mod, ha_bridge,
    ha_overview, hub_client as hc, services, utils, ws_gateway as wg,
)
from custom_components.window_controller_gateway import discovery


# ==================== L2：_bg_tasks 完成即自摘 ====================
class TestTrackEntryTask:
    def test_task_is_removed_when_done(self):
        async def run():
            container = {}

            async def noop():
                return None

            task = asyncio.ensure_future(noop())
            utils.track_entry_task(container, task)
            assert container["_bg_tasks"] == [task]
            await task
            await asyncio.sleep(0)
            assert container["_bg_tasks"] == [], "已完成任务仍留在 _bg_tasks（L-2 回潮）"

        asyncio.run(run())

    def test_two_tasks_only_remove_themselves(self):
        async def run():
            container = {}

            async def slow():
                await asyncio.sleep(0.01)

            async def fast():
                return None

            t1 = asyncio.ensure_future(slow())
            t2 = asyncio.ensure_future(fast())
            utils.track_entry_task(container, t1)
            utils.track_entry_task(container, t2)
            await t2
            await asyncio.sleep(0)
            assert container["_bg_tasks"] == [t1]
            await t1
            await asyncio.sleep(0)
            assert container["_bg_tasks"] == []

        asyncio.run(run())

    def test_none_task_is_tolerated(self):
        container = {}
        utils.track_entry_task(container, None)
        assert container["_bg_tasks"] == [None]

    def test_services_and_init_use_tracker(self):
        src = (services.__file__ and
               __import__("pathlib").Path(services.__file__).read_text(encoding="utf-8"))
        # v2.5.5（审计 G-8）：配对状态机抽到共享 pairing.begin_pairing 后，
        # services 不再直接持有 track_entry_task 调用；追踪收敛到共享 helper，
        # 三个入口（service/button/WS）统一由它登记 _bg_tasks。
        assert "from .pairing import begin_pairing" in src
        assert "begin_pairing(" in src
        pairing_src = (__import__("pathlib").Path(services.__file__).with_name(
            "pairing.py").read_text(encoding="utf-8"))
        assert "track_entry_task(entry_data" in pairing_src
        assert 'setdefault("_bg_tasks", []).append' not in src, (
            "services.py 仍在裸 append _bg_tasks（L-2 回潮）")
        assert 'setdefault("_bg_tasks", []).append' not in pairing_src, (
            "pairing.py 裸 append _bg_tasks（L-2 回潮）")


# ==================== L3：停机后的 HubClient 不得新建会话 ====================
class TestHubClientStoppedSession:
    def test_ensure_session_refuses_when_stopping(self, tmp_path):
        cli = hc.HubClient([], config_dir=str(tmp_path))
        cli._stopping = True
        with pytest.raises(RuntimeError):
            asyncio.run(cli._ensure_session())
        assert cli._session is None

    def test_panel_read_after_stop_returns_false_without_session(self, tmp_path):
        cli = hc.HubClient([], config_dir=str(tmp_path))
        cli.instance_id = "inst-1"
        cli._secret = "s" * 32
        asyncio.run(cli.async_stop())
        assert cli._stopping is True
        assert asyncio.run(cli.list_members()) is False
        assert cli._session is None, "停机后仍新建了 aiohttp 会话（L-3 回潮）"
        assert cli.last_op_error == "members_unavailable"


# ==================== L4：hub 后台协程异常必须留痕 ====================
class TestHubBackgroundTaskLogging:
    def test_flush_exception_is_logged(self, tmp_path, caplog):
        class _WS:
            def __aiter__(self):
                return self

            async def __anext__(self):
                # 先让事件循环跑一拍：_flush_loop 必须真的开始执行并抛错
                await asyncio.sleep(0.01)
                raise StopAsyncIteration

        class _CM:
            async def __aenter__(self):
                return _WS()

            async def __aexit__(self, *a):
                return False

            def __await__(self):
                async def _get():
                    return self
                return _get().__await__()

        cli = hc.HubClient([], config_dir=str(tmp_path))
        cli.instance_id = "inst-1"
        cli._secret = "s" * 32
        cli._session = SimpleNamespace(closed=False)

        async def fake_open_ws(_session):
            return _CM()

        async def boom_flush(_ws):
            raise RuntimeError("flush boom")

        async def stay_keepalive():
            await asyncio.sleep(3600)

        cli._open_ws = fake_open_ws
        cli._flush_loop = boom_flush
        cli._keepalive_loop = stay_keepalive

        with caplog.at_level("WARNING"):
            asyncio.run(cli._session_once())
        msgs = [r.getMessage() for r in caplog.records]
        assert any("flush_loop" in m and "异常退出" in m for m in msgs), (
            "后台协程异常被 gather 静默吞掉（L-4 回潮）: %r" % msgs)
        assert not any("keepalive_loop" in m for m in msgs), "自己 cancel 的子任务不该误报"


# ==================== L5：_closing 时内层 handler 协程不预构造 ====================
class TestDedupFactory:
    @pytest.mark.asyncio
    async def test_closing_does_not_call_factory(self, monkeypatch):
        from test_v1733_protocol_hardening import _mk

        handler, _pub = _mk(monkeypatch)
        handler._closing = True
        made = []

        async def inner():
            made.append("ran")

        def factory():
            made.append("factory")
            return inner()

        outer = handler._dispatch_with_dedup(factory, "005_1_SN", 1.0)
        handler._schedule_async_task(outer)
        await asyncio.sleep(0)
        assert made == [], "_closing 后仍构造了内层 handler 协程（L-5 回潮）"

    @pytest.mark.asyncio
    async def test_factory_runs_once_and_duplicate_skips_factory(self, monkeypatch):
        from test_v1733_protocol_hardening import _mk

        handler, _pub = _mk(monkeypatch)
        made = []

        async def inner():
            made.append("ran")

        await handler._dispatch_with_dedup(lambda: inner(), "005_2_SN", 100.0)
        assert made == ["ran"]
        await handler._dispatch_with_dedup(lambda: inner(), "005_2_SN", 100.5)
        assert made == ["ran"], "去重命中时工厂不应被调用"


# ==================== L6：重启后设备编号按既有最大值续 ====================
class TestDeviceNumberRestart:
    def test_helper_parses_trailing_number(self):
        assert dm_mod._device_number_in_name("开窗器 1234-5678 (#12)") == 12
        assert dm_mod._device_number_in_name("开窗器 1234-5678") == 0
        assert dm_mod._device_number_in_name(None) == 0
        assert dm_mod._device_number_in_name(123) == 0

    def test_setup_uses_max_from_cached_names(self, tmp_path):
        import test_audit_2026_09_30_fixes as prev

        mgr = prev._mgr(tmp_path)
        mgr.devices["50051"] = {"sn": "50051", "name": "开窗器 1-1 (#03)",
                                "type": c.DEVICE_TYPE_WINDOW_OPENER, "status": "unknown",
                                "attributes": {}}
        mgr.devices["50052"] = {"sn": "50052", "name": "开窗器 1-2 (#07)",
                                "type": c.DEVICE_TYPE_WINDOW_OPENER, "status": "unknown",
                                "attributes": {}}

        async def no_registry():
            raise RuntimeError("no registry in this stub")

        mgr._get_device_registry = no_registry
        asyncio.run(mgr.setup())
        assert mgr._next_device_number == 8, (
            "删过设备后重启仍按 len+1 => 与现存 (#07) 撞号（L-6 回潮）")

    def test_setup_uses_registry_original_name_after_restart(self, tmp_path):
        """真正的重启形态：回填缓存的名字不带编号，编号只在注册表原始 name 里。"""
        import test_audit_2026_09_30_fixes as prev

        mgr = prev._mgr(tmp_path)
        gw = mgr.gateway_sn
        mgr.hass.data[c.DOMAIN][c.DEVICE_TO_GATEWAY_MAPPING] = {"50051": gw}

        class _Reg:
            def async_get_device(self, identifiers=None):
                return SimpleNamespace(name="开窗器 1111-5005 (#12)")

        async def fake_registry():
            return _Reg()

        mgr._get_device_registry = fake_registry
        asyncio.run(mgr.setup())
        assert mgr._next_device_number == 13


# ==================== L7：纯空白 WS 令牌不得静默关闭认证 ====================
class TestWhitespaceTokenRejected:
    @pytest.mark.asyncio
    async def test_whitespace_only_is_error_but_explicit_empty_is_allowed(self, monkeypatch):
        from custom_components.window_controller_gateway.config_flow import OptionsFlow

        captured = {}

        def fake_show_form(self, **kw):
            captured["form"] = kw
            return {"type": "form"}

        def fake_create_entry(self, **kw):
            captured["entry"] = kw
            return {"type": "create_entry"}

        monkeypatch.setattr(OptionsFlow, "async_show_form", fake_show_form, raising=False)
        monkeypatch.setattr(OptionsFlow, "async_create_entry", fake_create_entry, raising=False)
        entry = SimpleNamespace(entry_id="e", data={c.CONF_GATEWAY_SN: "1001ABCDEF"},
                                options={})
        base = {
            "discovery_interval": 300, "auto_discovery": True, "debug_logging": False,
            c.CONF_EXPOSE_COVER_AS_CURTAIN: False,
            c.CONF_WS_GATEWAY_ENABLED: True, c.CONF_WS_GATEWAY_PORT: 9001,
        }
        flow = OptionsFlow(entry)
        await flow.async_step_options({**base, c.CONF_WS_GATEWAY_TOKEN: "   "})
        assert "form" in captured and "entry" not in captured, (
            "纯空白令牌被 strip 成空串后当留空放行（L-7 回潮）")
        assert captured["form"]["errors"][c.CONF_WS_GATEWAY_TOKEN] == "invalid_ws_token"

        captured.clear()
        await flow.async_step_options({**base, c.CONF_WS_GATEWAY_TOKEN: ""})
        assert "entry" in captured, "显式留空（不认证）仍是合法 D-1 形态"
        assert captured["entry"]["data"][c.CONF_WS_GATEWAY_TOKEN] == ""


# ==================== L8：unignore 未命中 = 明确幂等成功 ====================
class TestUnignoreIdempotentReceipt:
    def test_miss_logs_idempotent_success_not_raise(self, monkeypatch):
        msgs = []

        class _L:
            def info(self, msg, *a):
                msgs.append(("info", msg % a if a else msg))

            def warning(self, msg, *a):
                msgs.append(("warning", msg % a if a else msg))

            def error(self, msg, *a):
                msgs.append(("error", msg % a if a else msg))

        async def fake_unignore(hass, sn):
            return False

        monkeypatch.setattr(discovery, "async_unignore_gateway", fake_unignore)
        monkeypatch.setattr(services, "_LOGGER", _L())
        asyncio.run(services.handle_unignore_gateway(
            SimpleNamespace(), SimpleNamespace(data={"gateway_sn": "GW404"})))
        assert any(lv == "info" and "幂等成功" in m for lv, m in msgs), msgs
        assert not any("已取消忽略" in m for _lv, m in msgs), "未命中不得说已取消"


# ==================== L9：overview 列表型属性非 list 容错 ====================
class _St:
    def __init__(self, state, attributes):
        self.state = state
        self.attributes = attributes


class _States:
    def __init__(self, mapping):
        self._m = mapping

    def get(self, entity_id):
        return self._m.get(entity_id)


def _ov_entity(domain, entity_id, state):
    return (SimpleNamespace(entity_id=entity_id, domain=domain, platform="x",
                            device_id="d", disabled_by=None, entity_category=None),
            state)


def _ov_device():
    return SimpleNamespace(id="d", name="设备", name_by_user=None, area_id=None,
                           model="m", manufacturer="x")


class TestOverviewListAttrTolerance:
    def test_non_list_modes_and_sources_do_not_break_payload(self):
        ents = {}
        e1, s1 = _ov_entity("light", "light.x", _St("on", {
            "effect_list": 123, "supported_color_modes": ["brightness"],
            "brightness": 128}))
        e2, s2 = _ov_entity("climate", "climate.x", _St("cool", {
            "fan_modes": 5, "hvac_modes": {"a": 1}, "swing_modes": "x",
            "swing_horizontal_modes": 9, "preset_modes": None}))
        e3, s3 = _ov_entity("media_player", "media_player.x", _St("playing", {
            "source_list": 7, "supported_features": 0, "media_title": "t"}))
        for ent, st in ((e1, s1), (e2, s2), (e3, s3)):
            ents[ent.entity_id] = st
        hass = SimpleNamespace(states=_States(ents))

        light = ha_overview._ha_device_payload(hass, _ov_device(), [e1], "light", None)
        assert light["effects"] == []
        climate = ha_overview._ha_device_payload(hass, _ov_device(), [e2], "climate", None)
        assert climate["fan_modes"] == [] and climate["hvac_modes"] == []
        assert climate["swing_modes"] == [] and climate["swing_horizontal_modes"] == []
        assert climate["preset_modes"] == []
        media = ha_overview._ha_device_payload(hass, _ov_device(), [e3], "media_player", None)
        assert media["sources"] == []

    def test_valid_lists_still_pass_through(self):
        ent, st = _ov_entity("light", "light.x", _St("on", {
            "effect_list": ["candle", 3, ""], "supported_color_modes": ["brightness"]}))
        hass = SimpleNamespace(states=_States({ent.entity_id: st}))
        light = ha_overview._ha_device_payload(hass, _ov_device(), [ent], "light", None)
        assert light["effects"] == ["candle"]


# ==================== L10：expired 分支网关条目补 name ====================
class TestExpiredGatewayName:
    def test_missing_gateway_entry_has_name(self):
        data = {"e1": {"_setup_complete": True, "gateway_sn": "GW1",
                       "mqtt_handler": SimpleNamespace(
                           connected=True, last_gateway_report_time=None),
                       "device_manager": SimpleNamespace(
                           devices={}, gateway_sn="GW1", _closed=False)}}
        hass = SimpleNamespace(
            data={c.DOMAIN: data},
            config_entries=SimpleNamespace(async_entries=lambda domain: [
                SimpleNamespace(entry_id="e2", disabled_by=None,
                                data={c.CONF_GATEWAY_SN: "GW2"}, options={}),
                SimpleNamespace(entry_id="e3", disabled_by=None,
                                data={c.CONF_GATEWAY_SN: "GW3"}, options={})]),
            async_create_task=lambda coro: asyncio.ensure_future(coro))
        srv = wg.WsGatewayServer(hass, host="127.0.0.1", port=9999, token="tok")
        srv._last_good_gateways = {"type": "gateway_list", "gateways": []}
        srv._incomplete_since = __import__("time").monotonic() - 10000.0
        payload = srv._gateway_list_payload()
        assert payload is not None
        by_sn = {g["sn"]: g for g in payload["gateways"]}
        assert "GW2" in by_sn and by_sn["GW2"]["online"] is False
        assert isinstance(by_sn["GW2"].get("name"), str) and by_sn["GW2"]["name"], (
            "expired 分支补齐的缺失网关缺 name 键（L-10 回潮）")


# ==================== C：ha_overview 纯模块 + api re-export 兼容 ====================
class TestHaOverviewModuleExtraction:
    def test_module_is_pure_and_api_reexports(self):
        import pathlib
        src = pathlib.Path(ha_overview.__file__).read_text(encoding="utf-8")
        assert "register_view" not in src and "HomeAssistantView" not in src, (
            "纯映射模块不该再挂 HTTP View/路由")
        assert api._build_ha_overview is ha_overview._build_ha_overview
        assert api._ha_primary_type is ha_overview._ha_primary_type
        assert api._room_registry is ha_overview._room_registry
        assert "from .ha_overview import _build_ha_overview" in (
            pathlib.Path(ha_bridge.__file__).read_text(encoding="utf-8"))
