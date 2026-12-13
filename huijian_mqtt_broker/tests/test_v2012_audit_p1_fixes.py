"""v2.0.12 审计 P1 修复回归钉（2026-12-13）。

覆盖：
- P1-1a 局域网 WS：条目长期 setup 失败时，残缺快照超过宽限期必须降级为
  实时视图（健康网关的增删改照常生效；缺失网关标离线、设备保留）。
- P1-1b 云 hub：残缺持续超过宽限期必须允许部分快照上行，不再永久停推。
- P1-2 运行时新增设备也登记 device_id→SN；注册表删除补状态通知与移除回调
  （否则 Q-14 修复在真实路径上不生效，且重配对后实体不重建）。
- P1-3 005 直字段 position/state 归一到 r_travel/status（不再是死键）。
"""
import asyncio
import time
from types import SimpleNamespace

import pytest

from custom_components.window_controller_gateway import utils as gw_utils
from custom_components.window_controller_gateway.const import (
    DEVICE_STATUS_CLOSED,
    DEVICE_STATUS_OPEN,
    DEVICE_TO_GATEWAY_MAPPING,
    DEVICE_TYPE_WINDOW_OPENER,
    DOMAIN,
    WS_SNAPSHOT_INCOMPLETE_GRACE_SECONDS,
)
from custom_components.window_controller_gateway.device_manager import (
    WindowControllerDeviceManager,
)
from custom_components.window_controller_gateway.hub_client import (
    HUB_SNAPSHOT_INCOMPLETE_GRACE_S,
    HubClient,
)
from custom_components.window_controller_gateway.mqtt_handler import (
    WindowControllerMQTTHandler,
)
from custom_components.window_controller_gateway.ws_gateway import WsGatewayServer

GW1 = "1001AAAA0001"
GW2 = "1001BBBB0002"
DEV1 = "500500000001"
DEV2 = "500500000002"


# ==================== 公共替身 ====================


class _CE:
    def __init__(self, entries=None):
        self._entries = list(entries or [])

    def async_entries(self, domain):
        return list(self._entries)


class _Hass:
    def __init__(self, data=None, entries=None):
        self.data = {DOMAIN: data if data is not None else {}}
        self.config_entries = _CE(entries)
        self.config = SimpleNamespace(config_dir="/config")


def _entry(sn):
    return SimpleNamespace(data={"gateway_sn": sn}, disabled_by=None)


# ==================== P1-1a：WS 残缺快照宽限/降级 ====================


def _ws_server(entries_data, ce_entries=None):
    hass = _Hass(entries=(ce_entries if ce_entries is not None
                          else [_entry(GW1), _entry(GW2)]))
    srv = WsGatewayServer(hass, host="127.0.0.1", port=9001, token="tok12345")
    srv._entries_data = lambda: entries_data
    return srv


def _handler():
    return SimpleNamespace(connected=True,
                           last_gateway_report_time=time.monotonic())


def _manager():
    return SimpleNamespace(devices={DEV1: {"attributes": {"r_travel": 30}}})


def _seed_last_good(srv):
    srv._last_good_gateways = {
        "type": "gateway_list",
        "gateways": [{"sn": GW1, "online": True}, {"sn": GW2, "online": True}],
    }
    srv._last_good_devices = {
        "type": "device_list",
        "devices": [
            {"sn": DEV1, "gwSn": GW1, "position": 10, "state": 1},
            {"sn": DEV2, "gwSn": GW2, "position": 20, "state": 1},
        ],
    }


def test_ws_incomplete_snapshot_served_within_grace():
    srv = _ws_server([(GW1, {"mqtt_handler": _handler(),
                             "device_manager": _manager()})])
    _seed_last_good(srv)
    assert srv._gateway_list_payload()["gateways"] == srv._last_good_gateways["gateways"], \
        "reload 宽限期内仍须回上一份完整快照（Q-08 原语义不倒退）"
    assert srv._device_list_payload()["devices"] == srv._last_good_devices["devices"]


def test_ws_incomplete_snapshot_degrades_after_grace():
    srv = _ws_server([(GW1, {"mqtt_handler": _handler(),
                             "device_manager": _manager()})])
    _seed_last_good(srv)
    srv._incomplete_since = time.monotonic() - WS_SNAPSHOT_INCOMPLETE_GRACE_SECONDS - 1

    gw = srv._gateway_list_payload()
    by_sn = {g["sn"]: g["online"] for g in gw["gateways"]}
    assert by_sn == {GW1: True, GW2: False}, (
        "宽限期过后必须降级为实时视图：健康网关保留真实在线态，"
        "缺失网关如实标离线而不是整表冻结")

    dev = srv._device_list_payload()
    by_sn = {d["sn"]: d for d in dev["devices"]}
    assert by_sn[DEV1]["position"] == 30, "健康网关的位置必须已更新（旧实现冻结在 10）"
    assert by_sn[DEV2]["position"] == 20, "缺失网关的最后已知设备仍须保留，避免整台被剪"


def test_ws_snapshot_recovers_and_resets_grace():
    srv = _ws_server([(GW1, {"mqtt_handler": _handler(),
                             "device_manager": _manager()})])
    _seed_last_good(srv)
    srv._incomplete_since = time.monotonic() - WS_SNAPSHOT_INCOMPLETE_GRACE_SECONDS - 1
    srv._gateway_list_payload()

    # 第二个条目补齐（reload 完成）
    m2 = SimpleNamespace(devices={DEV2: {"attributes": {"r_travel": 55}}})
    srv._entries_data = lambda: [
        (GW1, {"mqtt_handler": _handler(), "device_manager": _manager()}),
        (GW2, {"mqtt_handler": _handler(), "device_manager": m2}),
    ]
    dev = srv._device_list_payload()
    assert {d["sn"]: d["position"] for d in dev["devices"]} == {
        DEV1: 30, DEV2: 55}
    assert srv._incomplete_since is None, "恢复完整后宽限计时必须复位"


def test_ws_all_entries_deleted_still_returns_empty():
    srv = _ws_server([], ce_entries=[])
    _seed_last_good(srv)
    assert srv._gateway_list_payload() == {"type": "gateway_list", "gateways": []}, \
        "条目真删完必须如实回空（期望数同步下降，不是残缺）"


# ==================== P1-1b：云快照宽限/降级 ====================


def _hub_client(tmp_path):
    m1 = SimpleNamespace(gateway_sn=GW1,
                         devices={DEV1: {"attributes": {"r_travel": 30}}},
                         _closed=False)
    return HubClient(
        [m1],
        config_dir=str(tmp_path),
        expected_managers_fn=lambda: 2,
        view_builder=lambda sn, gw, dev: {"sn": sn, "gwSn": gw},
    )


def test_hub_partial_snapshot_not_authoritative_within_grace(tmp_path):
    client = _hub_client(tmp_path)
    _items, authoritative = client.build_state_snapshot()
    assert authoritative is False, "reload 宽限内不得把残缺集合当权威全量"


def test_hub_partial_snapshot_degrades_after_grace(tmp_path):
    client = _hub_client(tmp_path)
    client.build_state_snapshot()
    client._snapshot_degraded_since = (
        time.monotonic() - HUB_SNAPSHOT_INCOMPLETE_GRACE_S - 1)
    items, authoritative = client.build_state_snapshot()
    assert authoritative is True, (
        "残缺持续超过宽限期必须允许部分快照上行，否则云端状态永久停更、"
        "15 分钟后全部网关显示离线")
    assert [i["sn"] for i in items] == [DEV1]


# ==================== P1-2：运行时设备登记 + 删除闭环 ====================


class _DeviceRegistry:
    def async_get_or_create(self, **kwargs):
        sn = next(iter(kwargs["identifiers"]))[1]
        return SimpleNamespace(id="uuid-" + sn)


def _bare_dm():
    """够用的真实 DeviceManager（不跑 __init__，避免存储/文件依赖）。"""
    dm = object.__new__(WindowControllerDeviceManager)
    dm.hass = _Hass({DEVICE_TO_GATEWAY_MAPPING: {}})
    dm.hass.config_entries = SimpleNamespace(
        async_get_entry=lambda entry_id: SimpleNamespace(entry_id=entry_id),
        async_entries=lambda domain: [],
    )
    dm.gateway_sn = GW1
    dm.entry = SimpleNamespace(entry_id="e1")
    dm.devices = {}
    dm._closed = False
    dm._device_id_to_sn = {}
    dm._manually_removed_devices = set()
    dm._status_listeners = []
    dm._device_added_callbacks = []
    dm._device_removed_callbacks = []
    dm._device_update_callbacks = {}
    dm._format_device_name = lambda sn, name: name
    dm._save_device_to_gateway_mapping = lambda: None
    dm._save_manually_removed_devices = lambda: None
    dm._load_device_to_gateway_mapping = lambda: dm.hass.data[DOMAIN][DEVICE_TO_GATEWAY_MAPPING]

    async def _noop_added(sn, name, dtype):
        return None

    async def _registry():
        return _DeviceRegistry()

    dm._notify_device_added_callbacks = _noop_added
    dm._get_device_registry = _registry
    return dm


@pytest.mark.asyncio
async def test_runtime_add_device_registers_registry_id(monkeypatch):
    monkeypatch.setattr(gw_utils, "via_device_kwargs", lambda registry, sn: {})
    dm = _bare_dm()
    await dm.add_device(DEV1, "窗", DEVICE_TYPE_WINDOW_OPENER)
    assert dm._device_id_to_sn == {"uuid-" + DEV1: DEV1}, (
        "运行时新增设备必须登记 device_id→SN；只靠 setup 回填会让 Q-14 "
        "的删除监听在绝大多数路径上反查为空")


@pytest.mark.asyncio
async def test_registry_remove_notifies_and_runs_removed_callbacks():
    dm = _bare_dm()
    dm.devices[DEV1] = {"sn": DEV1, "name": "窗", "type": DEVICE_TYPE_WINDOW_OPENER}
    dm._device_id_to_sn["uuid-" + DEV1] = DEV1
    dm.hass.data[DOMAIN][DEVICE_TO_GATEWAY_MAPPING][DEV1] = GW1

    status_calls = []
    removed_calls = []
    dm._status_listeners.append(lambda gw, sn: status_calls.append((gw, sn)))

    async def _removed(sn, name, dtype):
        removed_calls.append((sn, name, dtype))

    dm._device_removed_callbacks.append(_removed)
    dm.hass.async_create_task = asyncio.get_running_loop().create_task

    dm._on_device_registry_updated(SimpleNamespace(
        data={"action": "remove", "device_id": "uuid-" + DEV1}))
    await asyncio.sleep(0)

    assert DEV1 in dm._manually_removed_devices, "必须记入手动删除名单（防重启复活）"
    assert DEV1 not in dm.devices
    assert DEV1 not in dm.hass.data[DOMAIN][DEVICE_TO_GATEWAY_MAPPING]
    assert ("uuid-" + DEV1) not in dm._device_id_to_sn
    assert status_calls == [(GW1, DEV1)], "删除必须标脏，LAN/云快照立即淘汰"
    assert removed_calls == [(DEV1, "窗", DEVICE_TYPE_WINDOW_OPENER)], (
        "各平台移除回调必须跑：否则 created_* 会话短路会让重新配对后的 "
        "cover/sensor/number 永久缺失")


# ==================== P1-3：005 直字段归一 ====================


class _DM:
    def __init__(self, devices):
        self.devices = dict(devices)
        self.calls = []

    def get_device(self, sn):
        return self.devices.get(sn)

    async def update_device_status(self, sn, status, attributes=None):
        self.calls.append((sn, status, attributes or {}))


def _handler_for(dm):
    return WindowControllerMQTTHandler(_Hass(), GW1, dm)


@pytest.mark.asyncio
async def test_005_direct_position_updates_r_travel():
    dm = _DM({DEV1: {"sn": DEV1, "status": "unknown", "attributes": {}}})
    h = _handler_for(dm)
    data = {"sn": DEV1, "position": 65, "battery": 105}
    await h._handle_ctype_005_inner({"id": 1, "sn": DEV1, "data": data}, "005", data)
    _sn, status, attrs = dm.calls[-1]
    assert attrs.get("r_travel") == 65, (
        "直字段 position 必须归一到 r_travel（旧实现写死键 'position'，"
        "实体/WS/云三条通道都不读）")
    assert "position" not in attrs, "不得再写无人读取的死键"
    assert attrs.get("voltage") == 10.5, "既有 battery 归一不得回退"
    assert status == DEVICE_STATUS_OPEN


@pytest.mark.asyncio
async def test_005_direct_state_derives_status_without_position():
    dm = _DM({DEV1: {"sn": DEV1, "status": "unknown", "attributes": {}}})
    h = _handler_for(dm)
    data = {"sn": DEV1, "state": 0}
    await h._handle_ctype_005_inner({"id": 1, "sn": DEV1, "data": data}, "005", data)
    _sn, status, attrs = dm.calls[-1]
    assert status == DEVICE_STATUS_CLOSED
    assert "state" not in attrs, "不得再写无人读取的死键"


@pytest.mark.asyncio
async def test_005_attrs_still_win_and_keep_priority():
    dm = _DM({DEV1: {"sn": DEV1, "status": "unknown", "attributes": {}}})
    h = _handler_for(dm)
    data = {"sn": DEV1, "position": 90,
            "attrs": [{"attribute": "r_travel", "value": "30"}]}
    await h._handle_ctype_005_inner({"id": 1, "sn": DEV1, "data": data}, "005", data)
    _sn, status, attrs = dm.calls[-1]
    assert attrs.get("r_travel") == 30, "attrs 数组必须保持既有优先级（后者覆盖前者）"
    assert status == DEVICE_STATUS_OPEN
