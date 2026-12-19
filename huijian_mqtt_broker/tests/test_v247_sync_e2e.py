"""v2.4.7 端到端：在 HA 里新建「区域 + 设备」，下一帧目录里必须有它们。

这条测试走的是**真链路**，没有把发现层或推送层打桩：
  注册表变化 → HomeSyncCoordinator 事件 → build_snapshot(force=True)
  → api._build_ha_overview → 帧里出现新设备与新区域。

为什么单独一条：2.4.6 的教训是"分类层改了、载荷层没改"，单元测试各自绿而链路是断的。
这里以"用户能看到什么"为断言口径。
"""
import asyncio
from types import SimpleNamespace

from custom_components.window_controller_gateway import api as api_mod
from custom_components.window_controller_gateway import ha_overview as ho_mod
from custom_components.window_controller_gateway import ha_bridge, home_sync
from custom_components.window_controller_gateway.const import DOMAIN


# ── 可变的注册表替身（测试过程中往里加条目）──────────────────────────

class _AreaReg:
    def __init__(self):
        self.areas = {}

    def async_get_area(self, area_id):
        return self.areas.get(area_id)


class _DeviceReg:
    def __init__(self):
        self.devices = []


class _EntityReg:
    def __init__(self):
        self.entities = {}


class _State:
    def __init__(self, entity_id, state, attributes=None):
        self.entity_id = entity_id
        self.state = state
        self.attributes = attributes or {}


class _States:
    def __init__(self):
        self._states = {}

    def add(self, state):
        self._states[state.entity_id] = state

    def get(self, entity_id):
        return self._states.get(entity_id)

    def async_all(self):
        return list(self._states.values())


class _Bus:
    def __init__(self):
        self.listeners = []

    def async_listen(self, event_type, callback):
        self.listeners.append((event_type, callback))

        def _unsub():
            self.listeners = [x for x in self.listeners if x[1] is not callback]

        return _unsub

    def fire(self, event_type, data):
        for name, callback in list(self.listeners):
            if name == event_type:
                callback(SimpleNamespace(data=data))


def _running_loop():
    """v2.5.0：真实 HA 的 `hass.loop` 恒非空，桩必须对齐（见 test_v240 同款注释）。"""
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


class _FakeHass:
    def __init__(self):
        self.data = {DOMAIN: {}}
        self.bus = _Bus()
        self.states = _States()
        self.is_running = True
        self.tasks = []

    @property
    def loop(self):
        """每次访问时求值（桩可能在同步上下文构造、async 用例里跑）。"""
        return _running_loop()

    def async_create_task(self, coro, *args, **kwargs):
        task = asyncio.ensure_future(coro)
        self.tasks.append(task)
        return task


class _CapturingServer:
    """假装是 ws_gateway：被通知推送时，把"此刻客户端会收到的那份目录"抓下来。"""

    def __init__(self, hass):
        self.hass = hass
        self.frames = []

    def push_home_snapshot(self):
        self.frames.append(ha_bridge.build_snapshot(self.hass, force=True))


def _device(device_id, name, area_id=None):
    return SimpleNamespace(
        id=device_id, name=name, name_by_user=None, area_id=area_id,
        manufacturer="新厂商", model="new-model",
        entry_type=None, disabled_by=None, via_device_id=None, identifiers=[],
    )


def _entity(entity_id, device_id):
    return SimpleNamespace(
        entity_id=entity_id, domain=entity_id.split(".", 1)[0],
        device_id=device_id, platform="demo_integration", disabled_by=None,
        entity_category=None, unique_id=entity_id,
    )


def test_new_device_and_area_reach_the_next_frame(monkeypatch):
    """新区域 + 新设备（未知域）⇒ 下一帧里两条都在，且推送是注册表事件自己触发的。"""
    hass = _FakeHass()
    areas, devices, entities = _AreaReg(), _DeviceReg(), _EntityReg()
    # v2.5.3（审计 C）：构建器搬去 ha_overview
    monkeypatch.setattr(ho_mod, "_room_registry", lambda _h: areas)
    monkeypatch.setattr(api_mod.dr, "async_get", lambda _h: devices)
    monkeypatch.setattr(api_mod.er, "async_get", lambda _h: entities)
    monkeypatch.setattr(home_sync, "HOME_SYNC_DEBOUNCE_S", 0.02)
    monkeypatch.setattr(home_sync, "HOME_SYNC_MIN_INTERVAL_S", 0)
    ha_bridge.clear_cache()

    server = _CapturingServer(hass)
    hass.data[DOMAIN]["_ws_gateway"] = server

    async def scenario():
        coordinator = home_sync.HomeSyncCoordinator(hass)
        await coordinator.async_start()
        try:
            # 基线：空房子
            assert ha_bridge.build_snapshot(hass, force=True)["devices"] == []

            # ── 用户操作：新建区域「书房」，再添一台 text 域设备放进去 ──
            areas.areas["area_study"] = SimpleNamespace(name="书房")
            devices.devices.append(_device("dev-new", "新风控制器", "area_study"))
            entities.entities["text.mode"] = _entity("text.mode", "dev-new")
            hass.states.add(_State("text.mode", "自动", {"friendly_name": "模式"}))

            # HA 的真实事件序列：先建区域，再建设备/实体
            hass.bus.fire("area_registry_updated", {"action": "create", "area_id": "area_study"})
            hass.bus.fire("device_registry_updated", {"action": "create", "device_id": "dev-new"})
            hass.bus.fire("entity_registry_updated", {"action": "create", "entity_id": "text.mode"})
            await asyncio.sleep(0.2)

            assert server.frames, "注册表变化没有触发任何一帧推送（自动同步就是断的）"
            frame = server.frames[-1]
            names = [d["name"] for d in frame["devices"]]
            assert "新风控制器" in names, "新设备没有进下一帧：%s" % names
            assert "书房" in (frame.get("areas") or []), "新区域没有进下一帧：%s" % frame.get("areas")
            card = next(d for d in frame["devices"] if d["name"] == "新风控制器")
            assert card["room"] == "书房", "新设备的房间没解析出来"
            assert card["domain"] == "other", "未知域应归 other 只读卡，实际 %s" % card["domain"]
        finally:
            await coordinator.async_stop()

    asyncio.run(scenario())


def test_registry_churn_is_coalesced_into_one_frame(monkeypatch):
    """一次"建设备"会连发好几条注册表事件：只该推一帧，别把上行打成流水。"""
    hass = _FakeHass()
    areas, devices, entities = _AreaReg(), _DeviceReg(), _EntityReg()
    monkeypatch.setattr(ho_mod, "_room_registry", lambda _h: areas)
    monkeypatch.setattr(api_mod.dr, "async_get", lambda _h: devices)
    monkeypatch.setattr(api_mod.er, "async_get", lambda _h: entities)
    monkeypatch.setattr(home_sync, "HOME_SYNC_DEBOUNCE_S", 0.05)
    monkeypatch.setattr(home_sync, "HOME_SYNC_MIN_INTERVAL_S", 0)
    ha_bridge.clear_cache()

    server = _CapturingServer(hass)
    hass.data[DOMAIN]["_ws_gateway"] = server

    async def scenario():
        coordinator = home_sync.HomeSyncCoordinator(hass)
        await coordinator.async_start()
        try:
            devices.devices.append(_device("dev-new", "新灯", "area_x"))
            entities.entities["light.x"] = _entity("light.x", "dev-new")
            hass.states.add(_State("light.x", "on", {"friendly_name": "新灯"}))
            for _ in range(6):
                hass.bus.fire("device_registry_updated", {"action": "create", "device_id": "dev-new"})
            await asyncio.sleep(0.25)
            assert len(server.frames) == 1, "合并窗失效，推了 %d 帧" % len(server.frames)
        finally:
            await coordinator.async_stop()

    asyncio.run(scenario())
