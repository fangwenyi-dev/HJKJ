"""2026-12-12 复审确认批：LoRa 网关真实缺陷的回归钉。

按修复批次分节；每条钉都对应一个**已复现**的缺陷形态，而不是实现细节。
"""
import asyncio
import concurrent.futures
import json
from types import MethodType, SimpleNamespace

import pytest


# ══════════════ 1. P1：cleanup 收口混合 Future ══════════════

def _cleanup_target(loop):
    from custom_components.window_controller_gateway.mqtt_handler import (
        _lifecycle as lc,
    )

    obj = SimpleNamespace(
        hass=SimpleNamespace(loop=loop,
                             async_create_task=lambda c, **k: asyncio.ensure_future(c)),
        gateway_sn="GW", _closing=False, _dispatch_tasks=set(),
        pairing_timeout_handle=None, _bind_ops={}, _check_task=None,
        _reconnect_task=None, _unsub_rsp=None, _status_callbacks={},
    )
    obj._register_dispatch = MethodType(lc._LifecycleMixin._register_dispatch, obj)
    obj._schedule_async_task = MethodType(lc._LifecycleMixin._schedule_async_task, obj)
    obj.cleanup = MethodType(lc._LifecycleMixin.cleanup, obj)
    return obj


@pytest.mark.asyncio
async def test_cleanup_wraps_thread_futures_instead_of_typeerror():
    """P1 原形：只登记一个 concurrent Future，cleanup 不得抛 TypeError。"""
    loop = asyncio.get_running_loop()
    obj = _cleanup_target(loop)
    thread_future = concurrent.futures.Future()      # pending，cleanup 应能取消
    obj._register_dispatch(thread_future)

    await asyncio.wait_for(obj.cleanup(), timeout=5)

    assert thread_future.cancelled(), "线程派发未来必须被取消，不许活到 cleanup 之后"
    assert obj._dispatch_tasks == set(), "登记集合必须清空"


@pytest.mark.asyncio
async def test_cleanup_handles_mixed_task_and_thread_future():
    """混合集合（事件循环 Task + 线程 Future）同样要能收口。"""
    loop = asyncio.get_running_loop()
    obj = _cleanup_target(loop)

    task = asyncio.create_task(asyncio.sleep(30))
    thread_future = concurrent.futures.Future()
    obj._register_dispatch(task)
    obj._register_dispatch(thread_future)

    await asyncio.wait_for(obj.cleanup(), timeout=5)

    assert task.cancelled()
    assert thread_future.cancelled()
    assert obj._dispatch_tasks == set()


@pytest.mark.asyncio
async def test_schedule_from_worker_thread_registers_concurrent_future():
    """P1 根因钉：HA 的同步 MQTT 回调在线程池跑 ⇒ 登记的必须是 concurrent Future。

    这不是模拟形态：`_schedule_async_task` 在**没有运行-loop 的线程**里
    走 `run_coroutine_threadsafe`，返回值就是 concurrent.futures.Future。
    """
    loop = asyncio.get_running_loop()
    obj = _cleanup_target(loop)
    holder = {}

    async def _slow():
        await asyncio.sleep(30)

    def _worker():
        obj._schedule_async_task(_slow())
        holder["f"] = next(iter(obj._dispatch_tasks))

    await asyncio.wait_for(asyncio.to_thread(_worker), timeout=5)

    assert isinstance(holder["f"], concurrent.futures.Future), \
        "线程派发没有登记 concurrent Future——P1 的根因形态已变，钉需重写"
    await asyncio.wait_for(obj.cleanup(), timeout=5)
    assert holder["f"].cancelled() or holder["f"].done()


# ══════════════ 2. P2-1：已清空 manager 不得被 hub 采纳 ══════════════

def test_hub_managers_excludes_closed_manager():
    """`cleanup()` 过的 manager 仍在 hass.data 里（卸载失败形态），但必须被跳过。"""
    import importlib
    gw_init = importlib.import_module("custom_components.window_controller_gateway")
    from custom_components.window_controller_gateway.const import DOMAIN

    live = SimpleNamespace(_closed=False, devices={"D1": {}}, gateway_sn="GW1")
    dead = SimpleNamespace(_closed=True, devices={}, gateway_sn="GW2")
    hass = SimpleNamespace(
        data={DOMAIN: {
            "entry-live": {"_setup_complete": True, "device_manager": live},
            "entry-dead": {"_setup_complete": True, "device_manager": dead},
        }},
    )

    assert gw_init._hub_managers(hass) == [live], \
        "已销毁 manager 被 hub 采纳 ⇒ 空设备表会被当权威全量上行（云端删设备）"


def test_hub_snapshot_not_authoritative_with_closed_manager(tmp_path):
    """即使 manager 集合里混进退化的对象，快照也不得标权威。"""
    from custom_components.window_controller_gateway import hub_client as hc

    class Closed:
        gateway_sn = "GW-DEAD"
        devices = {}
        _closed = True

        def add_status_listener(self, cb):
            pass

        def remove_status_listener(self, cb):
            pass

    client = hc.HubClient(
        [Closed()], config_dir=str(tmp_path),
        expected_managers_fn=lambda: 1,
        view_builder=lambda sn, gw, dev: {"sn": sn},
    )
    items, authoritative = client.build_state_snapshot()

    assert items == []
    assert authoritative is False, \
        "已销毁 manager 的空快照被标权威 ⇒ hub 按本批键集淘汰该网关全部设备"


def test_device_manager_cleanup_marks_closed():
    """cleanup 必须置 closed 位（卸载失败时 hub/后续 ensure 才能识别死对象）。"""
    from custom_components.window_controller_gateway.device_manager import (
        WindowControllerDeviceManager,
    )

    class _Hass:
        def __init__(self):
            self.data = {}

        async def async_add_executor_job(self, fn, *a):
            return fn(*a)

        def async_create_task(self, coro, **kw):
            coro.close()
            return None

    entry = SimpleNamespace(data={"gateway_sn": "GW0000000001"},
                            entry_id="e1", options={})
    dm = WindowControllerDeviceManager(_Hass(), entry)
    assert dm._closed is False
    asyncio.run(dm.cleanup())
    assert dm._closed is True


# ══════════════ 3. P3-4：ack 失败不吞噬处理 ══════════════

def _handler_for_ack(monkeypatch, publish):
    from custom_components.window_controller_gateway import const as c
    import custom_components.window_controller_gateway.mqtt_handler as mh_mod
    from custom_components.window_controller_gateway.mqtt_handler import (
        WindowControllerMQTTHandler,
    )

    monkeypatch.setattr(mh_mod.mqtt, "async_publish", publish)

    class _DM:
        def __init__(self):
            self.gateway_status = []
            self.device_updates = []

        async def update_gateway_status(self, status):
            self.gateway_status.append(status)

        async def update_device_status(self, sn, status, attributes=None):
            self.device_updates.append((sn, status, attributes))

        def _notify_status_listeners(self, sn):
            pass

        def get_device(self, sn):
            return {"sn": sn, "attributes": {}}

    dm = _DM()
    hass = SimpleNamespace(data={c.DOMAIN: {}}, loop=asyncio.get_running_loop(),
                           config=SimpleNamespace(config_dir="."))
    hass.async_create_task = lambda coro, **kw: asyncio.ensure_future(coro)
    handler = WindowControllerMQTTHandler(hass, "100122501207", dm)
    return handler, dm


@pytest.mark.asyncio
async def test_005_ack_failure_does_not_escape(monkeypatch):
    """005 处理体已跑完；ack 失败只能 warning，不许从 finally 逃出去。"""
    async def _boom(hass, topic, payload, qos=0, retain=False):
        raise RuntimeError("MQTT not ready")

    handler, dm = _handler_for_ack(monkeypatch, _boom)
    payload = {"head": "SH", "ctype": "005", "id": 9, "sn": handler.gateway_sn,
               "data": {"sn": "500534000001", "status": "open",
                        "battery": 120, "r_travel": 42}}

    # 不得抛（旧形态：finally 里的 ack 异常逃逸，任务异常无人取回）
    await handler._handle_ctype_005(payload, "005", payload["data"])

    assert dm.device_updates, "005 的状态更新必须先于 ack 落地"


@pytest.mark.asyncio
async def test_001_ack_failure_still_marks_gateway_online(monkeypatch):
    """001 的 ack 发布失败不得跳过随后的在线记账。"""
    async def _boom(hass, topic, payload, qos=0, retain=False):
        raise RuntimeError("MQTT not ready")

    handler, dm = _handler_for_ack(monkeypatch, _boom)
    payload = {"head": "SH", "ctype": "001", "id": 3, "sn": handler.gateway_sn,
               "data": {"vesion": "2.0.0"}}

    await handler._handle_ctype_001(payload, "001", payload["data"])

    assert "online" in dm.gateway_status, \
        "001 ack 发布失败后没记在线——网关活着却被显示离线（002 已修过的同族）"


# ══════════════ 5. P3-6：改名保留用户 aliases ══════════════

def test_rename_preserves_user_aliases(monkeypatch):
    """改名只替换派生别名（<旧名> <按钮>），用户自加别名必须保留。"""
    import homeassistant.helpers.device_registry as dr_mod
    import homeassistant.helpers.entity_registry as er_mod
    from custom_components.window_controller_gateway import const as c
    from custom_components.window_controller_gateway.device_manager import (
        WindowControllerDeviceManager,
    )

    recorded = []

    class _ER:
        def async_get_entity_id(self, domain, platform, uid):
            return "button.fake_open"

        def async_get(self, entity_id):
            return SimpleNamespace(aliases={"我的开启叫法"})

        def async_update_entity(self, entity_id, **kw):
            recorded.append(dict(kw))

    monkeypatch.setattr(dr_mod, "async_get", lambda hass: SimpleNamespace(
        async_get_device=lambda identifiers=None: None))
    monkeypatch.setattr(er_mod, "async_get", lambda hass: _ER())

    hass = SimpleNamespace(
        data={c.DOMAIN: {}}, config=SimpleNamespace(config_dir="."),
        config_entries=SimpleNamespace(
            async_get_entry=lambda eid: None, async_entries=lambda d: []),
    )
    entry = SimpleNamespace(entry_id="e1",
                            data={c.CONF_GATEWAY_SN: "GW0000000001"}, options={})
    dm = WindowControllerDeviceManager(hass, entry)
    dm.devices["500534000001"] = {"sn": "500534000001", "name": "旧名",
                                  "type": c.DEVICE_TYPE_WINDOW_OPENER,
                                  "status": c.DEVICE_STATUS_OPEN,
                                  "attributes": {}, "last_update": 1.0}
    monkeypatch.setattr(dm, "_trigger_persistent_save", lambda: None)

    assert asyncio.run(dm.rename_device("500534000001", "新名")) is True
    assert recorded, "改名没有更新任何按钮别名"
    for kw in recorded:
        assert "我的开启叫法" in (kw.get("aliases") or set()), (
            "全量替换会丢掉用户自加别名；本次得到 %r" % (kw.get("aliases"),)
        )
    assert any("新名 开启" in (kw.get("aliases") or set()) for kw in recorded), \
        "新派生别名没有写进去"


# ══════════════ 6. P3-7：持久化失败记账按次结算 ══════════════

@pytest.mark.asyncio
async def test_persist_error_slot_cleared_by_successful_save(tmp_path):
    from custom_components.window_controller_gateway import persist
    from custom_components.window_controller_gateway.const import DOMAIN

    persist.take_last_save_error()                       # 清场

    bad = SimpleNamespace(config=SimpleNamespace(
        config_dir=str(tmp_path / "no" / "such" / "dir")), data={DOMAIN: {}})
    await persist.save_persistent_data(bad)
    assert persist.take_last_save_error(), "坏路径必须先留下失败账"

    # 再造一次失败，让槽里带着旧账；随后成功写盘不得再报旧账
    await persist.save_persistent_data(bad)
    good = SimpleNamespace(config=SimpleNamespace(config_dir=str(tmp_path)),
                           data={DOMAIN: {}})

    async def _exec(fn, *a):
        return fn(*a)

    good.async_add_executor_job = _exec
    await persist.save_persistent_data(good)
    assert persist.take_last_save_error() is None, \
        "成功写盘后仍取到上一次失败账 ⇒ 日志把本次成功谎报成未落盘"


# ══════════════ 7. P3-11：hub_base 归一化 ══════════════

def test_resolve_hub_base_strips_trailing_slash():
    from custom_components.window_controller_gateway import hub_client as hc

    assert hc.resolve_hub_base("https://hub.example.com/") == "https://hub.example.com"
    assert hc.resolve_hub_base("", env={hc.HUB_BASE_ENV: "http://h:1/"}) == "http://h:1"


# ══════════════ 8. P3-12：legacy device_status 键归一 ══════════════

@pytest.mark.asyncio
async def test_legacy_device_status_normalizes_position_and_voltage(monkeypatch):
    """legacy 分支写进设备缓存的键必须是实体真正读的 r_travel/voltage。"""
    from custom_components.window_controller_gateway import const as c
    import custom_components.window_controller_gateway.mqtt_handler as mh_mod
    from custom_components.window_controller_gateway.mqtt_handler import (
        WindowControllerMQTTHandler,
    )

    recorded = []

    class _DM:
        devices = {"500534000001": {"name": "x"}}

        def get_device(self, sn):
            return self.devices.get(sn)

        async def update_device_status(self, sn, status, attributes=None):
            recorded.append((sn, status, attributes))

        def _notify_status_listeners(self, sn):
            pass

    captured = {}

    async def _fake_sub(hass, topic, cb, qos):
        captured["cb"] = cb
        return lambda: None

    monkeypatch.setattr(mh_mod.mqtt, "async_subscribe", _fake_sub)

    loop = asyncio.get_running_loop()
    hass = SimpleNamespace(data={c.DOMAIN: {}}, loop=loop,
                           config=SimpleNamespace(config_dir="."))
    hass.async_create_task = lambda coro, **kw: asyncio.ensure_future(coro)
    handler = WindowControllerMQTTHandler(hass, "100122501207", _DM())
    handler._remember_mqtt_client = lambda: None

    await handler._do_subscribe_topics()
    cb = captured["cb"]
    cb(SimpleNamespace(payload=json.dumps({
        "gateway_sn": handler.gateway_sn,
        "type": "device_status",
        "device_sn": "500534000001",
        "status": "open",
        "position": 42,
        "battery": 120,
    })))
    await asyncio.sleep(0)

    assert recorded, "legacy device_status 未落到 update_device_status"
    _sn, _status, attrs = recorded[-1]
    assert attrs.get("r_travel") == 42, "legacy position 未归一为 r_travel（实体读不到）"
    assert attrs.get("voltage") == 12.0, "legacy battery 未归一为 voltage（实体读不到）"
    assert "position" not in attrs and "battery" not in attrs, \
        "写回无人读的旧键＝静默失效面，必须只留实体真正消费的键"

