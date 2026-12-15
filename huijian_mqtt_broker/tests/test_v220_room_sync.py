"""v2.2.0：房间自动同步（HA 区域 → 加载项 → 小程序）。

覆盖：
- DeviceManager.get_ha_area_name 从设备注册表 area_id + 区域注册表取名；
- LAN device_list / device_update 与云快照三条通道都带 room（空串＝未分房）；
- 设备注册表 update（area_id/name_by_user 变化）会触发状态监听，立即推送；
- 取不到/异常一律空串，不拖垮状态上行。
"""
from types import SimpleNamespace

import homeassistant.helpers.area_registry as area_mod

from custom_components.window_controller_gateway import const as c
from custom_components.window_controller_gateway import device_manager as dm_mod
from custom_components.window_controller_gateway import hub_client as hc
from custom_components.window_controller_gateway.ws_gateway import (
    ha_area_name,
)
from test_ws_gateway import FakeDM, FakeHandler, make_server

GW_SN = "100122501207"
DEV_SN = "500500000001"
OTHER_SN = "500500000002"


# ==================== 1. 区域名取值 ====================

class _DeviceReg:
    def __init__(self, entry):
        self._entry = entry
        self.calls = []

    def async_get_device(self, identifiers=None, connections=None):
        self.calls.append(frozenset(identifiers or ()))
        return self._entry


class _AreaReg:
    def __init__(self, areas):
        self.areas = dict(areas)
        self.by_getter = []

    def async_get_area(self, area_id):
        self.by_getter.append(area_id)
        return self.areas.get(area_id)


def _make_dm(monkeypatch, device_entry, area_reg):
    hass = SimpleNamespace(
        data={c.DOMAIN: {}},
        config=SimpleNamespace(config_dir="."),
        config_entries=SimpleNamespace(
            async_get_entry=lambda eid: None, async_entries=lambda d: []),
    )
    entry = SimpleNamespace(entry_id="e1", data={c.CONF_GATEWAY_SN: GW_SN}, options={})
    monkeypatch.setattr(dm_mod, "async_get", lambda _hass: _DeviceReg(device_entry))
    monkeypatch.setattr(area_mod, "async_get", lambda _hass: area_reg)
    return dm_mod.WindowControllerDeviceManager(hass, entry)


def test_device_manager_reads_area_name_via_device_area_id(monkeypatch):
    entry = SimpleNamespace(area_id="area_living", name_by_user=None)
    area = _AreaReg({"area_living": SimpleNamespace(name="  客厅  ")})
    dm = _make_dm(monkeypatch, entry, area)
    assert dm.get_ha_area_name(DEV_SN) == "客厅"


def test_unassigned_or_missing_area_is_empty_string(monkeypatch):
    # 设备没有 area_id → 未分房
    dm = _make_dm(monkeypatch, SimpleNamespace(area_id=None), _AreaReg({}))
    assert dm.get_ha_area_name(DEV_SN) == ""
    # 区域被删/查不到 → 同样按未分房，不抛
    dm = _make_dm(monkeypatch, SimpleNamespace(area_id="gone"), _AreaReg({}))
    assert dm.get_ha_area_name(DEV_SN) == ""


# ==================== 2. 三条通道都带 room ====================

class _RoomDM(FakeDM):
    def __init__(self, rooms, gateway_sn="GW"):
        super().__init__(devices={
            sn: {"attributes": {"r_travel": 30}} for sn in (DEV_SN, OTHER_SN)
        }, gateway_sn=gateway_sn)
        self._rooms = rooms

    def get_ha_custom_name(self, device_sn):
        return ""

    def get_ha_area_name(self, device_sn):
        return self._rooms.get(device_sn, "")


def test_lan_list_and_update_carry_room():
    dm = _RoomDM({DEV_SN: "客厅"})
    server = make_server(entries={
        "GW": (FakeHandler("GW"), dm),
    })
    server._find_entry = lambda _gw: {"device_manager": dm}
    by_sn = {d["sn"]: d for d in server._device_list_payload()["devices"]}
    assert by_sn[DEV_SN]["room"] == "客厅"
    assert by_sn[OTHER_SN]["room"] == "", "未分房设备也写空串（小程序据此归未分配）"
    upd = server._device_update_payload("GW", DEV_SN)
    assert upd["room"] == "客厅"
    upd2 = server._device_update_payload("GW", OTHER_SN)
    assert upd2["room"] == ""


def test_cloud_snapshot_carries_room(tmp_path):
    dm = _RoomDM({DEV_SN: "茶室"})
    client = hc.HubClient([dm], config_dir=str(tmp_path), session=object())
    items, _auth = client.build_state_snapshot()
    by_sn = {it["sn"]: it for it in items}
    assert by_sn[DEV_SN]["room"] == "茶室"
    assert by_sn[OTHER_SN]["room"] == ""


def test_missing_area_getter_degrades_to_empty_string():
    # 老管理器/测试替身没有 get_ha_area_name：不抛、不拖垮整帧
    class _NoArea:
        devices = {DEV_SN: {"attributes": {}}}
        gateway_sn = "GW"

    assert ha_area_name(_NoArea(), DEV_SN) == ""


# ==================== 3. 房间变化触发即时推送 ====================

def test_device_registry_update_notifies_status_listeners():
    dm = object.__new__(dm_mod.WindowControllerDeviceManager)
    dm.hass = SimpleNamespace(data={})
    dm.gateway_sn = "GW"
    dm.devices = {DEV_SN: {"sn": DEV_SN}}
    dm._device_id_to_sn = {"dev-uuid": DEV_SN}
    dm._closed = False
    calls = []
    dm._notify_status_listeners = lambda sn: calls.append(sn)

    # area_id 变化 → 立即标脏推送
    dm._on_device_registry_updated(SimpleNamespace(data={
        "action": "update", "device_id": "dev-uuid",
        "changes": {"area_id": "old"},
    }))
    assert calls == [DEV_SN]

    # 与展示无关的元数据更新 → 不推
    calls.clear()
    dm._on_device_registry_updated(SimpleNamespace(data={
        "action": "update", "device_id": "dev-uuid",
        "changes": {"sw_version": "1.0"},
    }))
    assert calls == []
