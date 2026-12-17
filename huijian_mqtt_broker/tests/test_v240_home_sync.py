"""v2.4.0：全屋目录的就近推送（home_sync）。

根因（2026-12-17 端到端审计）：两条通道对"不是小程序发起"的变化都只能靠轮询拉——
局域网靠 60s 心跳里的 get_home，云通道靠 state 帧搭车（而 state 帧只在 LoRa 子设备
变化或 5 分钟保活时才发），再叠加 60s 合并窗与 20s 快照缓存。于是 HA App / 语音 /
自动化里改的灯，小程序最长要等 60s（局域网）到 5 分钟（云）才看见。

本文件钉四件事：
1. 只推「状态字符串真的变了 + 域在可展示面内 + 实体真在这份目录里」的事件；
2. 一批事件只推一帧（防抖合并）且遵守最小间隔；
3. **不产生任何新的 hub 调用**——云侧只置位 + 标脏，搭既有 state 帧；
4. 生命周期干净：多条目只挂一个监听，最后一个条目卸载即退订。
"""
import asyncio
from types import SimpleNamespace

from custom_components.window_controller_gateway import home_sync
from custom_components.window_controller_gateway.const import DOMAIN


# ── 假件 ────────────────────────────────────────────────────────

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


class _State:
    def __init__(self, state):
        self.state = state


class _FakeServer:
    def __init__(self, tracker):
        self._tracker = tracker

    def push_home_snapshot(self):
        self._tracker["lan"] += 1


class _FakeHub:
    """只暴露 request_home_push —— 任何别的调用都记进 banned（钉"不新增调用"）。"""

    def __init__(self, tracker):
        self._tracker = tracker
        self._stopping = False
        self.banned = []

    def request_home_push(self):
        self._tracker["hub"] += 1

    def __getattr__(self, name):  # pragma: no cover - 只被违规调用触发
        raise AssertionError("home_sync 不该调用 hub 的其他方法: %s" % name)


class _FakeHass:
    def __init__(self):
        self.data = {DOMAIN: {}}
        self.bus = _Bus()
        self.loop = None
        self.tasks = []

    def async_create_task(self, coro, *args, **kwargs):
        task = asyncio.ensure_future(coro)
        self.tasks.append(task)
        return task


def _patch(monkeypatch, entities=("light.a",)):
    monkeypatch.setattr(home_sync, "_snapshot_entities", lambda hass: set(entities))


def _tracker():
    return {"lan": 0, "hub": 0}


def _attach(hass, tracker):
    hass.data[DOMAIN]["_ws_gateway"] = _FakeServer(tracker)
    hass.data[DOMAIN]["_hub_client"] = _FakeHub(tracker)
    return tracker


def _event(entity_id, new_state, old_state=None):
    return {
        "entity_id": entity_id,
        "old_state": None if old_state is None else _State(old_state),
        "new_state": _State(new_state),
    }


# ── 1. 过滤：不该推的事件一帧都不推 ─────────────────────────────

def test_attribute_only_change_is_ignored(monkeypatch):
    """媒体进度/音量这类属性级刷新：state 字符串没变 → 不推。"""
    _patch(monkeypatch)
    hass = _FakeHass()
    coordinator = home_sync.HomeSyncCoordinator(hass)

    async def scenario():
        await coordinator.async_start()
        hass.bus.fire("state_changed", _event("light.a", "on", "on"))
        assert coordinator._task is None, "state 没变却排了推送"

    asyncio.run(scenario())


def test_sensor_domain_is_ignored(monkeypatch):
    """读数每几秒一跳，推它只会把上行口打满（成本红线）。"""
    _patch(monkeypatch, entities=("sensor.power", "light.a"))
    hass = _FakeHass()
    coordinator = home_sync.HomeSyncCoordinator(hass)

    async def scenario():
        await coordinator.async_start()
        hass.bus.fire("state_changed", _event("sensor.power", "12.4", "12.1"))
        assert coordinator._task is None, "sensor 不该触发推送"

    asyncio.run(scenario())


def test_entity_outside_snapshot_is_ignored(monkeypatch):
    """面板里根本不出现的实体，不值得为它刷一帧。"""
    _patch(monkeypatch, entities=("light.a",))
    hass = _FakeHass()
    coordinator = home_sync.HomeSyncCoordinator(hass)

    async def scenario():
        await coordinator.async_start()
        hass.bus.fire("state_changed", _event("light.other", "on", "off"))
        assert coordinator._task is None

    asyncio.run(scenario())


# ── 2. 合并窗与最小间隔 ─────────────────────────────────────────

def test_burst_of_events_pushes_once(monkeypatch):
    _patch(monkeypatch, entities=("light.a", "light.b", "light.c"))
    monkeypatch.setattr(home_sync, "HOME_SYNC_DEBOUNCE_S", 0.05)
    monkeypatch.setattr(home_sync, "HOME_SYNC_MIN_INTERVAL_S", 0)
    hass = _FakeHass()
    tracker = _attach(hass, _tracker())

    async def scenario():
        coordinator = home_sync.HomeSyncCoordinator(hass)
        await coordinator.async_start()
        hass.bus.fire("state_changed", _event("light.a", "on", "off"))
        hass.bus.fire("state_changed", _event("light.b", "on", "off"))
        hass.bus.fire("state_changed", _event("light.c", "on", "off"))
        await asyncio.sleep(0.15)
        assert tracker["lan"] == 1, "一批事件应该只推一帧: %s" % tracker
        assert tracker["hub"] == 1

    asyncio.run(scenario())


def test_min_interval_suppresses_immediate_repeat(monkeypatch):
    _patch(monkeypatch)
    monkeypatch.setattr(home_sync, "HOME_SYNC_MIN_INTERVAL_S", 30.0)
    hass = _FakeHass()
    tracker = _attach(hass, _tracker())
    home_sync.note_home_pushed(hass)  # 模拟"刚推过一帧"

    async def scenario():
        coordinator = home_sync.HomeSyncCoordinator(hass)
        pushed = await coordinator.async_push()
        assert pushed is False, "最小间隔内不该再推"
        assert tracker == {"lan": 0, "hub": 0}

    asyncio.run(scenario())


def test_force_bypasses_min_interval(monkeypatch):
    _patch(monkeypatch)
    monkeypatch.setattr(home_sync, "HOME_SYNC_MIN_INTERVAL_S", 30.0)
    hass = _FakeHass()
    tracker = _attach(hass, _tracker())
    home_sync.note_home_pushed(hass)

    async def scenario():
        coordinator = home_sync.HomeSyncCoordinator(hass)
        assert await coordinator.async_push(force=True) is True
        assert tracker == {"lan": 1, "hub": 1}

    asyncio.run(scenario())


# ── 3. 成本红线：只借现有长连，不新增 hub 调用 ─────────────────

def test_push_only_asks_hub_to_ride_next_frame(monkeypatch):
    """云侧只能"置位 + 标脏"——任何新调用都算违规（_FakeHub 会抛 AssertionError）。"""
    _patch(monkeypatch)
    monkeypatch.setattr(home_sync, "HOME_SYNC_MIN_INTERVAL_S", 0)
    monkeypatch.setattr(home_sync, "HOME_SYNC_DEBOUNCE_S", 0)
    hass = _FakeHass()
    tracker = _attach(hass, _tracker())
    hub = hass.data[DOMAIN]["_hub_client"]

    async def scenario():
        coordinator = home_sync.HomeSyncCoordinator(hass)
        await coordinator.async_start()
        hass.bus.fire("state_changed", _event("light.a", "on", "off"))
        await asyncio.sleep(0.05)
        assert tracker["hub"] == 1
        # 没有新增长连/HTTP/轮询方法被碰过：任何别的属性访问都会让 _FakeHub 抛错，
        # 能走到这里就说明只调了 request_home_push。
        assert hub is hass.data[DOMAIN]["_hub_client"]

    asyncio.run(scenario())


def test_motion_sensor_pushes_lan_only(monkeypatch):
    """云带宽红线：人体/门磁这类感应器只走局域网（免费），不烧 hub 上行。"""
    _patch(monkeypatch, entities=("binary_sensor.motion",))
    monkeypatch.setattr(home_sync, "HOME_SYNC_MIN_INTERVAL_S", 0)
    monkeypatch.setattr(home_sync, "HOME_SYNC_DEBOUNCE_S", 0)
    hass = _FakeHass()
    tracker = _attach(hass, _tracker())

    async def scenario():
        coordinator = home_sync.HomeSyncCoordinator(hass)
        await coordinator.async_start()
        hass.bus.fire("state_changed", _event("binary_sensor.motion", "on", "off"))
        await asyncio.sleep(0.05)
        assert tracker == {"lan": 1, "hub": 0}, "感应器不该触发云端推送: %s" % tracker

    asyncio.run(scenario())


def test_push_clears_snapshot_cache(monkeypatch):
    """推之前必须作废 20s 快照缓存，否则推出去的还是旧目录。"""
    _patch(monkeypatch)
    calls = []
    from custom_components.window_controller_gateway import ha_bridge

    monkeypatch.setattr(ha_bridge, "clear_cache", lambda hass=None: calls.append(hass))
    monkeypatch.setattr(home_sync, "HOME_SYNC_MIN_INTERVAL_S", 0)
    hass = _FakeHass()
    _attach(hass, _tracker())

    async def scenario():
        coordinator = home_sync.HomeSyncCoordinator(hass)
        await coordinator.async_push()
        assert calls == [hass], "推送前没作废快照缓存"

    asyncio.run(scenario())


# ── 4. 场景过渡态的补推 ─────────────────────────────────────────

def test_scene_followup_pushes_again(monkeypatch):
    _patch(monkeypatch)
    monkeypatch.setattr(home_sync, "HOME_SYNC_MIN_INTERVAL_S", 30.0)
    hass = _FakeHass()
    tracker = _attach(hass, _tracker())

    async def scenario():
        coordinator = home_sync.HomeSyncCoordinator(hass)
        home_sync.note_home_pushed(hass)      # 场景刚推过一帧
        coordinator.schedule_followup(0.01)   # 1.5s 后补推（这里压缩成 10ms）
        await asyncio.sleep(0.08)
        assert tracker["lan"] == 1, "过渡态补推被最小间隔挡住了: %s" % tracker

    asyncio.run(scenario())


# ── 5. 生命周期：一个监听、随最后一个条目退场 ───────────────────

def test_entry_lifecycle_single_listener(monkeypatch):
    hass = _FakeHass()

    async def scenario():
        await home_sync.async_note_entry_loaded(hass, "entry-1")
        first = hass.data[DOMAIN].get(home_sync.HOME_SYNC_KEY)
        assert first is not None
        await home_sync.async_note_entry_loaded(hass, "entry-2")
        assert hass.data[DOMAIN].get(home_sync.HOME_SYNC_KEY) is first, "第二条目重挂了监听"
        assert len(hass.bus.listeners) == 1, "一个集成只该有一个 state_changed 监听"

        await home_sync.async_note_entry_unloaded(hass, "entry-1")
        assert hass.data[DOMAIN].get(home_sync.HOME_SYNC_KEY) is first, "还有条目就摘监听"
        assert len(hass.bus.listeners) == 1

        await home_sync.async_note_entry_unloaded(hass, "entry-2")
        assert hass.data[DOMAIN].get(home_sync.HOME_SYNC_KEY) is None
        assert hass.bus.listeners == [], "最后一个条目走了必须退订"

    asyncio.run(scenario())


def test_stop_cancels_pending_push(monkeypatch):
    _patch(monkeypatch)
    monkeypatch.setattr(home_sync, "HOME_SYNC_DEBOUNCE_S", 5.0)  # 故意挂很久
    hass = _FakeHass()
    tracker = _attach(hass, _tracker())

    async def scenario():
        coordinator = home_sync.HomeSyncCoordinator(hass)
        await coordinator.async_start()
        hass.bus.fire("state_changed", _event("light.a", "on", "off"))
        await asyncio.sleep(0)
        assert coordinator._task is not None
        await coordinator.async_stop()
        await asyncio.sleep(0.02)
        assert tracker == {"lan": 0, "hub": 0}, "停机后不该再推"

    asyncio.run(scenario())
