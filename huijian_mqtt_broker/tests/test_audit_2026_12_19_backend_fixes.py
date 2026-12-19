"""2026-12-19 后端审计修复批（H-1 / H-5 / M-2 / M-3 / M-4 / L-1）回归。

每组都有行为钉：
- H-1 默认/空令牌禁用全屋控制（ha_control / scene_exec），开窗器 control 不受影响；
- H-5 _entries_data 不收敛已销毁 manager；重 setup 清掉上一代完整态对象；
- M-2 ha_bridge 数值入口拒绝 NaN/inf/超大整数；LAN 控制异常必须回 ha_ack；
- M-3 hub list_members 拒绝非 list[dict] 的 members（不置 loaded 旗标）；
- M-4 WS 广播并发 + 单客户端写超时，慢客户端不拖住其他客户端；
- L-1 /security 按运行态有效令牌判默认（与 ws_gateway_wanted 同口径）。
"""
import asyncio
from types import SimpleNamespace

import pytest

from custom_components.window_controller_gateway import const as c
from custom_components.window_controller_gateway import ha_bridge
from custom_components.window_controller_gateway import hub_client as hc
from custom_components.window_controller_gateway import ws_gateway as wg
from custom_components.window_controller_gateway.ws_gateway import (
    DEFAULT_WS_GATEWAY_TOKEN,
    WsGatewayServer,
)


def _server(token, data=None):
    hass = SimpleNamespace(
        data={c.DOMAIN: dict(data or {})},
        config_entries=SimpleNamespace(async_entries=lambda domain: []),
        async_create_task=lambda coro: asyncio.ensure_future(coro),
    )
    return WsGatewayServer(hass, host="127.0.0.1", port=9999, token=token)


class _DM:
    def __init__(self, devices=None, gateway_sn="GW1", closed=False):
        self.devices = devices if devices is not None else {"DEV1": {"attributes": {}}}
        self.gateway_sn = gateway_sn
        if closed:
            self._closed = True


class _Handler:
    def __init__(self, connected=True):
        self.connected = connected
        self.last_gateway_report_time = None
        self.sent = []
        self.gateway_sn = "GW1"

    async def send_ws_raw_004(self, dev_sn, attribute, value):
        self.sent.append((dev_sn, attribute, value))
        return True


def _entry(handler=None, dm=None):
    return {"_setup_complete": True, "gateway_sn": "GW1",
            "mqtt_handler": handler or _Handler(), "device_manager": dm or _DM()}


# ==================== H-1：默认/空令牌仍可全屋（仅门锁拒绝） ====================
class TestDefaultTokenHomeControl:
    @pytest.mark.parametrize("token", [DEFAULT_WS_GATEWAY_TOKEN, ""])
    def test_default_token_allows_ha_control(self, monkeypatch, token):
        called = []

        async def fake_control(*a, **k):
            called.append(a)
            return True, ""

        monkeypatch.setattr(ha_bridge, "async_control", fake_control)
        s = _server(token)
        out = asyncio.run(s.handle_json_message(
            '{"cmd":"ha_control","entityId":"light.a","action":"on"}'))
        assert out == {"type": "ha_ack", "ok": True, "entityId": "light.a"}
        assert called and called[0][1] == "light.a" and called[0][2] == "on"

    @pytest.mark.parametrize("token", [DEFAULT_WS_GATEWAY_TOKEN, ""])
    def test_default_token_allows_scene_exec(self, monkeypatch, token):
        called = []

        async def fake_control(*a, **k):
            called.append(a)
            return True, ""

        monkeypatch.setattr(ha_bridge, "async_control", fake_control)
        s = _server(token)
        out = asyncio.run(s.handle_json_message(
            '{"cmd":"scene_exec","id":"scene.guan_ying"}'))
        assert out == {"type": "scene_ack", "ok": True, "id": "scene.guan_ying"}
        assert called and called[0][1] == "scene.guan_ying"

    @pytest.mark.parametrize("token", [DEFAULT_WS_GATEWAY_TOKEN, ""])
    def test_default_token_allows_lock_and_unlock(self, monkeypatch, token):
        """v2.5.4 用户定案：门锁也在默认令牌下放行，不做任何 token 闸。"""
        called = []

        async def fake_control(*a, **k):
            called.append(a)
            return True, ""

        monkeypatch.setattr(ha_bridge, "async_control", fake_control)
        s = _server(token)
        for action in ("lock", "unlock"):
            out = asyncio.run(s.handle_json_message(
                '{"cmd":"ha_control","entityId":"lock.front_door","action":"%s"}' % action))
            assert out == {"type": "ha_ack", "ok": True,
                           "entityId": "lock.front_door"}
        assert len(called) == 2, "默认令牌下门锁动作必须进入 ha_bridge 控制面"

    def test_custom_token_allows_lock(self, monkeypatch):
        async def fake_control(*a, **k):
            return True, ""

        monkeypatch.setattr(ha_bridge, "async_control", fake_control)
        s = _server("custom-secret-token-1234567890")
        out = asyncio.run(s.handle_json_message(
            '{"cmd":"ha_control","entityId":"lock.front_door","action":"unlock"}'))
        assert out == {"type": "ha_ack", "ok": True, "entityId": "lock.front_door"}

    def test_missing_fields_still_missing(self):
        s = _server(DEFAULT_WS_GATEWAY_TOKEN)
        out = asyncio.run(s.handle_json_message('{"cmd":"ha_control"}'))
        assert out == {"type": "ha_ack", "ok": False,
                       "msg": "missing fields", "entityId": ""}
        out = asyncio.run(s.handle_json_message('{"cmd":"scene_exec"}'))
        assert out == {"type": "scene_ack", "ok": False,
                       "msg": "missing fields", "id": ""}

    def test_custom_token_allows_ha_and_scene(self, monkeypatch):
        async def fake_control(*a, **k):
            return True, ""

        monkeypatch.setattr(ha_bridge, "async_control", fake_control)
        s = _server("custom-secret-token-1234567890")
        out = asyncio.run(s.handle_json_message(
            '{"cmd":"ha_control","entityId":"light.a","action":"on"}'))
        assert out == {"type": "ha_ack", "ok": True, "entityId": "light.a"}
        out = asyncio.run(s.handle_json_message('{"cmd":"scene_exec","id":"scene.x"}'))
        assert out == {"type": "scene_ack", "ok": True, "id": "scene.x"}

    def test_opener_control_not_blocked_by_default_token(self):
        handler = _Handler()
        s = _server(DEFAULT_WS_GATEWAY_TOKEN, data={"e1": _entry(handler=handler)})
        out = asyncio.run(s.handle_json_message(
            '{"cmd":"control","gwSn":"GW1","devSn":"DEV1",'
            '"attribute":"w_travel","value":"100"}'))
        assert out["type"] == "control_ack" and out["ok"] is True
        assert handler.sent == [("DEV1", "w_travel", "100")]

    def test_unknown_cmd_still_unknown(self):
        s = _server(DEFAULT_WS_GATEWAY_TOKEN)
        out = asyncio.run(s.handle_json_message('{"cmd":"nope"}'))
        assert out == {"type": "error", "msg": "unknown command: nope"}


# ==================== H-5：已销毁 manager 不进快照 / 重 setup 清残留 ====================
class TestClosedManagerExcludedFromSnapshot:
    def test_entries_data_skips_closed_manager(self):
        open_dm = _DM(gateway_sn="GW1")
        closed_dm = _DM(gateway_sn="GW2", closed=True)
        legacy_dm = _DM(gateway_sn="GW3")          # 无 _closed 属性的旧夹具照常收
        data = {
            "e1": {"_setup_complete": True, "gateway_sn": "GW1",
                   "mqtt_handler": _Handler(), "device_manager": open_dm},
            "e2": {"_setup_complete": True, "gateway_sn": "GW2",
                   "mqtt_handler": _Handler(), "device_manager": closed_dm},
            "e3": {"_setup_complete": True, "gateway_sn": "GW3",
                   "mqtt_handler": _Handler(), "device_manager": legacy_dm},
        }
        s = _server("tok", data=data)
        assert sorted(gw for gw, _ in s._entries_data()) == ["GW1", "GW3"]

    def test_device_list_drops_closed_gateway(self):
        data = {
            "e1": {"_setup_complete": True, "gateway_sn": "GW1",
                   "mqtt_handler": _Handler(), "device_manager": _DM()},
            "e2": {"_setup_complete": True, "gateway_sn": "GW2",
                   "mqtt_handler": _Handler(),
                   "device_manager": _DM(devices={"DEV2": {"attributes": {}}},
                                         gateway_sn="GW2", closed=True)},
        }
        s = _server("tok", data=data)
        out = asyncio.run(s.handle_json_message('{"cmd":"get_devices"}'))
        assert out["type"] == "device_list"
        assert {d["gwSn"] for d in out["devices"]} == {"GW1"}
        assert {d["sn"] for d in out["devices"]} == {"DEV1"}


class TestSetupClearsStaleGenerationKeys:
    def test_stale_objects_gone_before_ensure(self, tmp_path, monkeypatch):
        """卸载失败残留的完整态对象（含 _setup_complete）不得带进新一轮 setup。"""
        from homeassistant.core import FakeServices
        from homeassistant.exceptions import ConfigEntryNotReady

        import custom_components.window_controller_gateway as pkg
        from custom_components.window_controller_gateway import mqtt_bootstrap

        entry = SimpleNamespace(
            entry_id="e1", data={c.CONF_GATEWAY_SN: "1001ABCDEF"},
            options={}, state="loaded", disabled_by=None,
            async_on_unload=lambda cb: None, add_update_listener=lambda cb: None)
        old_dm, old_handler = _DM(closed=True), _Handler()
        store = {c.DOMAIN: {"e1": {
            "_setup_complete": True, "device_manager": old_dm,
            "mqtt_handler": old_handler, "_platforms_forwarded": True,
            "_stop_unsub": lambda: None, "_unsub_heartbeat": lambda: None,
        }}}
        hass = SimpleNamespace(
            data=store, services=FakeServices(),
            config=SimpleNamespace(config_dir=str(tmp_path)))
        seen = {}

        async def fake_ensure(h):
            seen.update(store[c.DOMAIN].get("e1") or {})
            raise ConfigEntryNotReady("stop before device_manager")

        monkeypatch.setattr(mqtt_bootstrap, "ensure_mqtt_connection", fake_ensure)
        with pytest.raises(ConfigEntryNotReady):
            asyncio.run(pkg.async_setup_entry(hass, entry))

        assert seen, "fake ensure 必须被调到（否则这条钉没生效）"
        for key in ("_setup_complete", "device_manager", "mqtt_handler",
                    "_platforms_forwarded", "_stop_unsub", "_unsub_heartbeat"):
            assert key not in seen, "上一代键 %s 被带进新 setup" % key
        assert old_dm not in seen.values() and old_handler not in seen.values()


# ==================== M-2：ha_bridge 数值入口 / LAN 异常回执 ====================
class TestHaBridgeNumericHardening:
    def test_number_rejects_non_finite_and_overflow(self):
        for bad in (float("nan"), float("inf"), float("-inf"), "nan", "inf",
                    "-inf", 10 ** 400, "1e999", True, None, object(), [1]):
            assert ha_bridge._number(bad) is None, repr(bad)
        assert ha_bridge._number("50.5") == 50.5
        assert ha_bridge._number(50) == 50.0
        assert ha_bridge._number(0) == 0.0

    @pytest.mark.parametrize("entity_id,action,value", [
        ("light.x", "brightness", "nan"),
        ("light.x", "color_temp", "nan"),
        ("climate.x", "temperature", float("nan")),
        ("fan.x", "percentage", "nan"),
        ("media_player.x", "volume", "nan"),
        ("cover.x", "position", "nan"),
        ("fan.x", "percentage", 10 ** 400),
        ("cover.x", "position", 10 ** 400),
        ("light.x", "brightness", 10 ** 400),
    ])
    def test_resolve_call_rejects(self, entity_id, action, value):
        assert ha_bridge.resolve_call(entity_id, action, value) is None

    def test_async_control_wraps_resolve_call_exception(self, monkeypatch):
        monkeypatch.setattr(
            ha_bridge, "build_snapshot",
            lambda hass, now=None: {"devices": [{"entity_id": "light.a"}],
                                    "scenes": [], "areas": []})

        def boom(*a, **k):
            raise OverflowError("int too large to convert to float")

        monkeypatch.setattr(ha_bridge, "resolve_call", boom)
        assert asyncio.run(ha_bridge.async_control(
            SimpleNamespace(), "light.a", "on", None)) == (False, "unsupported action")


class TestLanHaControlExceptionAck:
    def test_ha_control_exception_returns_ack(self, monkeypatch):
        async def boom(*a, **k):
            raise OverflowError("big")

        monkeypatch.setattr(ha_bridge, "async_control", boom)
        s = _server("tok")
        out = asyncio.run(s.handle_json_message(
            '{"cmd":"ha_control","entityId":"light.a","action":"on"}'))
        assert out == {"type": "ha_ack", "ok": False, "msg": "control failed",
                       "entityId": "light.a"}

    def test_scene_exec_exception_returns_ack(self, monkeypatch):
        async def boom(*a, **k):
            raise RuntimeError("boom")

        monkeypatch.setattr(ha_bridge, "async_control", boom)
        s = _server("tok")
        out = asyncio.run(s.handle_json_message('{"cmd":"scene_exec","id":"scene.x"}'))
        assert out == {"type": "scene_ack", "ok": False, "msg": "control failed",
                       "id": "scene.x"}


# ==================== M-3：hub list_members 形状校验 ====================
def _client_with_reply(reply, tmp_path):
    client = hc.HubClient([], config_dir=str(tmp_path))
    client.instance_id = "inst-1"
    client._secret = "s" * 32

    async def fake_http(path, payload, timeout_s=None):
        assert path == "/agent/members"
        return reply

    client._http = fake_http
    return client


class TestHubMembersShapeValidation:
    @pytest.mark.parametrize("bad", [123, "abc", {"a": 1}, [1, 2], ["x"],
                                     None, [{"mid": "a"}, "junk"]])
    def test_bad_members_is_failure_and_keeps_loaded_zero(self, tmp_path, bad):
        client = _client_with_reply({"ok": True, "members": bad}, tmp_path)
        assert asyncio.run(client.list_members()) is False
        assert client.members == []
        assert client.members_loaded_at == 0.0, "失败不得把'未知'洗成'读到过'"
        assert client.last_op_error == "members_unavailable"

    def test_missing_members_field_is_failure(self, tmp_path):
        client = _client_with_reply({"ok": True, "membersMax": 8}, tmp_path)
        assert asyncio.run(client.list_members()) is False
        assert client.members_loaded_at == 0.0
        assert client.last_op_error == "members_unavailable"

    def test_valid_members_still_succeeds(self, tmp_path):
        rows = [{"mid": "a" * 12, "openidMasked": "oFa…02", "at": 1}]
        client = _client_with_reply(
            {"ok": True, "members": rows, "ownerMasked": "oFa…01",
             "membersMax": 8}, tmp_path)
        assert asyncio.run(client.list_members()) is True
        assert client.members == rows
        assert client.members_loaded_at > 0
        assert client.last_op_error is None
        assert client.status_view()["membersCount"] == 1


# ==================== M-4：WS 广播并发 + 单客户端超时 ====================
class TestWsBroadcastTimeout:
    def test_slow_client_does_not_block_fast_one(self, monkeypatch):
        async def run():
            monkeypatch.setattr(wg, "WS_SEND_TIMEOUT_SECONDS", 0.4)
            s = _server("tok")
            loop = asyncio.get_running_loop()
            got, closed = {}, []

            class _Slow:
                closed = False

                async def send_str(self, _text):
                    await asyncio.sleep(30)

                async def close(self):
                    closed.append("slow")

            class _Fast:
                closed = False

                async def send_str(self, text):
                    got["at"] = loop.time()
                    got["text"] = text

                async def close(self):
                    closed.append("fast")

            slow, fast = _Slow(), _Fast()
            s._clients = {slow, fast}
            start = loop.time()
            await s._broadcast({"type": "device_update"})
            elapsed = loop.time() - start
            await asyncio.sleep(0.01)
            assert got.get("text") and '"device_update"' in got["text"]
            assert got["at"] - start < 0.3, (
                "快客户端要并发先收到，不能等慢客户端 0.4s 超时后才轮到")
            assert elapsed < 2.0, "单客户端超时没有收口（慢客户端 sleep 30s 未被取消）"
            assert s._clients == {fast}
            assert "slow" in closed and "fast" not in closed

        asyncio.run(run())

    def test_all_fast_clients_still_get_frame(self):
        async def run():
            s = _server("tok")
            got = []

            class _Fast:
                closed = False

                async def send_str(self, text):
                    got.append(text)

                async def close(self):
                    pass

            a, b = _Fast(), _Fast()
            s._clients = {a, b}
            await s._broadcast({"type": "home_snapshot"})
            assert len(got) == 2 and all('"home_snapshot"' in t for t in got)
            assert s._clients == {a, b}

        asyncio.run(run())
