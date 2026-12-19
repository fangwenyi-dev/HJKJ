"""v2.4.0 云通道「全屋 HA 设备」上行钉。

钉三件事：
  1. **计费纪律**：全屋目录只能搭已有的 `{"t":"state"}` 帧走，且内容没变就不带
     （稳态零额外字节）。小程序按 /state 调用次数计费，多一条定时上行＝翻倍。
  2. 内容变了要能上去，但受合并窗约束；用户刚操作过（_home_force）要立刻上去。
  3. 云侧命令 `ha_control` / `scene_exec` 与 LAN 同义，准入仍走 ha_bridge 白名单。
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace


from custom_components.window_controller_gateway import ha_bridge, hub_client
from custom_components.window_controller_gateway.hub_client import HubClient


CATALOG = {
    "devices": [
        {"device_id": "d1", "name": "射灯", "room": "办公室", "domain": "light",
         "entity_id": "light.she_deng", "id": "light.she_deng", "online": True,
         "on": False, "level": 0},
    ],
    "scenes": [{"id": "scene.guan_ying", "name": "观影", "kind": "scene", "room": "办公室"}],
    "areas": ["办公室"],
}


def make_client(monkeypatch, catalog=None, hass=True):
    managers = [SimpleNamespace(hass=SimpleNamespace())] if hass else []
    c = HubClient(managers, config_dir=".", base="https://hub.invalid")

    def fake_build(_hass):
        data = catalog if catalog is not None else CATALOG
        return data

    monkeypatch.setattr(ha_bridge, "build_snapshot", fake_build)
    return c


def commit_selected(client):
    """模拟一次真实成功发送：无副作用选帧 + 发送成功后提交记账（v2.5.5 G-2）。"""
    payload = client._home_for_push()
    if payload is not None:
        client._commit_home_pushed(payload)
    return payload


class TestHomePayload:
    def test_shape_and_rev(self, monkeypatch):
        c = make_client(monkeypatch)
        payload = c.build_home_payload()
        assert payload["devices"] == CATALOG["devices"]
        assert payload["scenes"] == CATALOG["scenes"]
        assert payload["areas"] == CATALOG["areas"]
        assert isinstance(payload["ts"], int)
        assert isinstance(payload["rev"], str) and len(payload["rev"]) == 16

    def test_rev_stable_for_same_content(self, monkeypatch):
        c = make_client(monkeypatch)
        a = c.build_home_payload()
        b = c.build_home_payload()
        assert a["rev"] == b["rev"], "同样的内容必须给同样的指纹，否则每轮都判成变化"

    def test_rev_changes_when_content_changes(self, monkeypatch):
        c = make_client(monkeypatch)
        first = c.build_home_payload()
        changed = dict(CATALOG)
        changed["devices"] = [dict(CATALOG["devices"][0], on=True, level=80)]
        monkeypatch.setattr(ha_bridge, "build_snapshot", lambda _h: changed)
        second = c.build_home_payload()
        assert first["rev"] != second["rev"]

    def test_no_hass_returns_none(self, monkeypatch):
        c = make_client(monkeypatch, hass=False)
        assert c.build_home_payload() is None

    def test_build_failure_returns_none(self, monkeypatch):
        c = make_client(monkeypatch)

        def boom(_hass):
            raise RuntimeError("registry exploded")

        monkeypatch.setattr(ha_bridge, "build_snapshot", boom)
        assert c.build_home_payload() is None, "增强面构建失败不许抛，也不许带空目录覆盖云端"


class TestCloudGatewayNames:
    """云模式的网关名：随 home 目录同一帧上行（不加 hub 调用次数）。"""

    def _client(self, monkeypatch, title="展厅网关", gw_sn="10012250123f"):
        from types import SimpleNamespace

        mgr = SimpleNamespace(
            hass=SimpleNamespace(), gateway_sn=gw_sn,
            gateway_name="慧尖网关 " + gw_sn[-4:],
            entry=SimpleNamespace(title=title, entry_id="e1"))
        c = HubClient([mgr], config_dir=".", base="https://hub.invalid")
        monkeypatch.setattr(ha_bridge, "build_snapshot",
                            lambda _h: {"devices": [], "scenes": [], "areas": []})
        return c

    def test_home_payload_carries_gateway_names(self, monkeypatch):
        c = self._client(monkeypatch)
        payload = c.build_home_payload()
        assert payload["gateways"] == [{"sn": "10012250123f", "name": "展厅网关"}]

    def test_generic_entry_title_falls_back(self, monkeypatch):
        c = self._client(monkeypatch, title="慧尖网关")
        payload = c.build_home_payload()
        # 通用标题过滤后落到 manager.gateway_name（默认按尾4唯一）
        assert payload["gateways"][0]["name"] == "慧尖网关 123f"

    def test_rev_changes_when_gateway_name_changes(self, monkeypatch):
        c = self._client(monkeypatch)
        first = c.build_home_payload()
        m = c._managers[0]
        m.entry.title = "办公室网关"
        second = c.build_home_payload()
        assert first["rev"] != second["rev"], "网关改名必须让 rev 变化（否则云通道不会重推目录）"

    def test_no_gateway_sn_is_skipped(self, monkeypatch):
        from types import SimpleNamespace

        c = HubClient([SimpleNamespace(hass=SimpleNamespace())],
                      config_dir=".", base="https://hub.invalid")
        monkeypatch.setattr(ha_bridge, "build_snapshot",
                            lambda _h: {"devices": [], "scenes": [], "areas": []})
        assert c.build_home_payload()["gateways"] == []


class TestHomeThrottle:
    def test_first_push_then_silent(self, monkeypatch):
        c = make_client(monkeypatch)
        assert commit_selected(c) is not None, "首帧必须带目录（云端可能还没有）"
        assert c._home_for_push() is None, "内容没变就不该带（稳态零额外字节）"

    def test_changed_within_window_is_held(self, monkeypatch):
        c = make_client(monkeypatch)
        commit_selected(c)                      # 第一帧带上去
        changed = dict(CATALOG)
        changed["devices"] = [dict(CATALOG["devices"][0], on=True, level=80)]
        monkeypatch.setattr(ha_bridge, "build_snapshot", lambda _h: changed)
        assert c._home_for_push() is None, "合并窗内内容变了也要等（HUB_HOME_MIN_INTERVAL_S）"

    def test_changed_after_window_is_pushed(self, monkeypatch):
        c = make_client(monkeypatch)
        commit_selected(c)
        changed = dict(CATALOG)
        changed["devices"] = [dict(CATALOG["devices"][0], on=True, level=80)]
        monkeypatch.setattr(ha_bridge, "build_snapshot", lambda _h: changed)
        # 手工把"上次发送时刻"推到窗口之外（不 sleep）
        c._home_sent_at = c._home_sent_at - hub_client.HUB_HOME_MIN_INTERVAL_S - 1
        assert c._home_for_push() is not None

    def test_forced_push_ignores_window(self, monkeypatch):
        c = make_client(monkeypatch)
        commit_selected(c)
        changed = dict(CATALOG)
        changed["devices"] = [dict(CATALOG["devices"][0], on=True, level=80)]
        monkeypatch.setattr(ha_bridge, "build_snapshot", lambda _h: changed)
        c._home_force = True
        assert commit_selected(c) is not None, "用户刚操作过，新状态要立刻顶上去"
        assert c._home_force is False, "强制位用一次就要清掉"

    def test_periodic_refresh_self_heals(self, monkeypatch):
        c = make_client(monkeypatch)
        commit_selected(c)
        # 内容没变，但到了定期整发窗口：必须再发一次（防上一次发送失败后云端永远停在旧目录）
        c._home_sent_at = c._home_sent_at - hub_client.HUB_HOME_REFRESH_S - 1
        assert c._home_for_push() is not None


class TestCloudHaCmd:
    def test_ha_control_ok_forwards_to_bridge(self, monkeypatch):
        c = make_client(monkeypatch)
        seen = []

        async def fake_control(hass, entity_id, action, value=None):
            seen.append((entity_id, action, value))
            return True, ""

        monkeypatch.setattr(ha_bridge, "async_control", fake_control)
        out = asyncio.run(c._handle_cmd({
            "action": "ha_control", "sn": "light.she_deng",
            "params": {"action": "brightness", "value": 62},
        }))
        assert out["ok"] is True
        assert seen == [("light.she_deng", "brightness", 62)]
        assert c._home_force is True, "操作成功后要强制带一次新目录"

    def test_scene_exec_presses(self, monkeypatch):
        c = make_client(monkeypatch)
        seen = []

        async def fake_control(hass, entity_id, action, value=None):
            seen.append((entity_id, action))
            return True, ""

        monkeypatch.setattr(ha_bridge, "async_control", fake_control)
        out = asyncio.run(c._handle_cmd({"action": "scene_exec", "sn": "scene.guan_ying"}))
        assert out["ok"] is True
        assert seen == [("scene.guan_ying", "press")]

    def test_bridge_rejection_surfaces_err(self, monkeypatch):
        c = make_client(monkeypatch)

        async def fake_control(hass, entity_id, action, value=None):
            return False, "device unavailable"

        monkeypatch.setattr(ha_bridge, "async_control", fake_control)
        out = asyncio.run(c._handle_cmd({
            "action": "ha_control", "sn": "lock.front_door",
            "params": {"action": "unlock"},
        }))
        assert out["ok"] is False and out["err"] == "device unavailable"

    def test_bad_params(self, monkeypatch):
        c = make_client(monkeypatch)
        out = asyncio.run(c._handle_cmd({"action": "ha_control", "sn": "", "params": {}}))
        assert out["err"] == "invalid_params"
        out2 = asyncio.run(c._handle_cmd({
            "action": "ha_control", "sn": "light.a", "params": {"value": 1},
        }))
        assert out2["err"] == "invalid_params", "缺 action 不许猜"

    def test_unknown_action_unchanged(self, monkeypatch):
        c = make_client(monkeypatch)
        out = asyncio.run(c._handle_cmd({"action": "nope"}))
        assert out == {"ok": False, "err": "unknown_action"}, "老协议面不许被改动"


class TestStateFrameCarriesHome:
    def test_frame_shape_when_home_due(self, monkeypatch):
        """真正跑一次 _flush_loop 的一轮：home 必须与 items 同一帧。"""
        c = make_client(monkeypatch)
        sent = []

        async def fake_send(_ws, payload):
            sent.append(payload)

        monkeypatch.setattr(c, "_send_json", fake_send)
        monkeypatch.setattr(c, "build_state_snapshot", lambda: ([{"sn": "5005A", "gwSn": "GW1"}], True))

        async def one_round():
            c._state_dirty.set()
            task = asyncio.ensure_future(c._flush_loop(ws=None))
            # 等它把一帧发出去
            for _ in range(50):
                await asyncio.sleep(0.01)
                if sent:
                    break
            c._stopping = True
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        asyncio.run(one_round())
        assert len(sent) == 1, "这一轮应恰好发一帧"
        payload = sent[0]
        assert payload["t"] == "state" and payload["items"]
        assert "home" in payload, "首帧必须带全屋目录"
        assert payload["home"]["rev"]

    def test_steady_state_adds_nothing(self, monkeypatch):
        """第二次上行不许再带 home（否则每次状态变化都多背 ~2KB）。"""
        c = make_client(monkeypatch)
        sent = []

        async def fake_send(_ws, payload):
            sent.append(payload)

        monkeypatch.setattr(c, "_send_json", fake_send)
        monkeypatch.setattr(c, "build_state_snapshot", lambda: ([{"sn": "5005A"}], True))
        # 先消耗掉首帧额度（不改内容）
        commit_selected(c)

        async def one_round():
            c._state_dirty.set()
            task = asyncio.ensure_future(c._flush_loop(ws=None))
            for _ in range(50):
                await asyncio.sleep(0.01)
                if sent:
                    break
            c._stopping = True
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        asyncio.run(one_round())
        assert sent and "home" not in sent[0], "稳态帧必须与升级前逐字节同形"
