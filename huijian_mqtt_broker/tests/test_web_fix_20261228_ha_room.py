# -*- coding: utf-8 -*-
"""P1-1（2026-12-28 审计）：HA 2026.12 子设备房间读写回归。

审计实锤的两条 HA 现行语义（见 `_audit_web_core_20261228/device_registry_ha.py`）：
  · 子设备自身 ``area_id`` 为 None 时，有效区域继承父设备
    （``async_get_effective_area_id``）；总览此前把 None 原样透出 → “未分配”。
  · ``DeviceRegistry.async_update_device`` 对子设备明确拒绝，必须调用
    ``async_update_child_device``；Web 保存房间此前走前者 → 稳定失败。

全部用注册表替身，不依赖真实 HA。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

import homeassistant.helpers.area_registry as area_mod
import homeassistant.helpers.device_registry as device_mod

from custom_components.window_controller_gateway import ha_overview as ho_mod
from custom_components.window_controller_gateway import services as svc_mod


# ── 总览读侧替身 ──────────────────────────────────────────────────────


class _Areas:
    def __init__(self, mapping):
        self.areas = dict(mapping)

    def async_get_area(self, area_id):
        return self.areas.get(area_id)


def _area(name):
    return SimpleNamespace(name=name)


def _main_device(device_id, name, *, area_id=None):
    return SimpleNamespace(
        id=device_id, name=name, name_by_user=None, area_id=area_id,
        manufacturer="Demo", model="Demo Model", entry_type=None,
        disabled_by=None, via_device_id=None, identifiers=[])


class _ChildNoMeta:
    """等价于 HA 2026.12 的 ChildDeviceEntry：没有 manufacturer/model/entry_type。"""

    __slots__ = ("id", "name", "name_by_user", "area_id", "disabled_by",
                 "identifiers", "parent_device_id")

    def __init__(self, device_id, name, *, area_id=None,
                 parent_device_id="d-parent", name_by_user=None):
        self.id = device_id
        self.name = name
        self.name_by_user = name_by_user
        self.area_id = area_id
        self.disabled_by = None
        self.identifiers = []
        self.parent_device_id = parent_device_id


def _entity(entity_id, device_id):
    return SimpleNamespace(
        entity_id=entity_id, domain=entity_id.split(".", 1)[0],
        device_id=device_id, platform="demo", disabled_by=None,
        entity_category=None, unique_id=entity_id)


class _State:
    def __init__(self, entity_id, state="off"):
        self.entity_id = entity_id
        self.state = state
        self.attributes = {"friendly_name": entity_id}


class _States:
    def __init__(self, states):
        self._states = {state.entity_id: state for state in states}

    def get(self, entity_id):
        return self._states.get(entity_id)

    def async_all(self):
        return list(self._states.values())


def _build_overview(monkeypatch, *, devices, children, areas):
    dev_reg = SimpleNamespace(devices=list(devices), child_devices=list(children))
    entities = []
    for index, device in enumerate(list(devices) + list(children)):
        entities.append(_entity("light.demo_%d" % index, device.id))
    ent_reg = SimpleNamespace(
        entities={entity.entity_id: entity for entity in entities})
    hass = SimpleNamespace(
        states=_States([_State(entity.entity_id) for entity in entities]))
    monkeypatch.setattr(ho_mod, "_room_registry", lambda _h: _Areas(areas))
    monkeypatch.setattr(ho_mod.dr, "async_get", lambda _h: dev_reg)
    monkeypatch.setattr(ho_mod.er, "async_get", lambda _h: ent_reg)
    return ho_mod._build_ha_overview(hass)


def _card(result, device_id):
    return next(
        device for device in result["devices"]
        if device["device_id"] == device_id)


def _areas():
    return {
        "area_print": _area("3d 打印"),
        "area_living": _area("客厅"),
        "area_office": _area("办公室"),
    }


# ── 1. 总览读侧：继承 / 覆盖 / 父区域变更 ────────────────────────────


def test_child_without_own_area_inherits_parent_effective_area(monkeypatch):
    parent = _main_device("d-parent", "Power Strip", area_id="area_print")
    child = _ChildNoMeta(
        "d-child", "Outlet 1", area_id=None, parent_device_id="d-parent",
        name_by_user="Outlet 1")
    result = _build_overview(
        monkeypatch, devices=[parent], children=[child], areas=_areas())

    card = _card(result, "d-child")
    # 兼容既有前端字段：有效区域进入 area_id / room，不再显示“未分配”。
    assert card["area_id"] == "area_print"
    assert card["room"] == "3d 打印"
    # 明确来源标记：父设备自己的房间不是继承来的。
    assert card["area_inherited"] is True
    assert _card(result, "d-parent")["area_inherited"] is False


def test_child_with_explicit_area_overrides_parent(monkeypatch):
    parent = _main_device("d-parent", "Power Strip", area_id="area_print")
    child = _ChildNoMeta(
        "d-child", "Outlet 1", area_id="area_living",
        parent_device_id="d-parent", name_by_user="Outlet 1")
    result = _build_overview(
        monkeypatch, devices=[parent], children=[child], areas=_areas())

    card = _card(result, "d-child")
    assert card["area_id"] == "area_living"
    assert card["room"] == "客厅"
    assert card["area_inherited"] is False


def test_child_inherits_new_parent_area_after_parent_moves(monkeypatch):
    parent = _main_device("d-parent", "Power Strip", area_id="area_print")
    child = _ChildNoMeta(
        "d-child", "Outlet 1", area_id=None, parent_device_id="d-parent",
        name_by_user="Outlet 1")
    result = _build_overview(
        monkeypatch, devices=[parent], children=[child], areas=_areas())
    assert _card(result, "d-child")["room"] == "3d 打印"

    parent.area_id = "area_office"
    result = _build_overview(
        monkeypatch, devices=[parent], children=[child], areas=_areas())
    card = _card(result, "d-child")
    assert card["area_id"] == "area_office"
    assert card["room"] == "办公室"
    assert card["area_inherited"] is True


def test_child_explicit_area_is_not_overridden_by_parent_move(monkeypatch):
    parent = _main_device("d-parent", "Power Strip", area_id="area_print")
    child = _ChildNoMeta(
        "d-child", "Outlet 1", area_id="area_living",
        parent_device_id="d-parent", name_by_user="Outlet 1")
    parent.area_id = "area_office"
    result = _build_overview(
        monkeypatch, devices=[parent], children=[child], areas=_areas())

    card = _card(result, "d-child")
    assert card["area_id"] == "area_living"
    assert card["room"] == "客厅"
    assert card["area_inherited"] is False


def test_child_with_no_area_and_parent_with_no_area_stays_unassigned(monkeypatch):
    parent = _main_device("d-parent", "Power Strip", area_id=None)
    child = _ChildNoMeta(
        "d-child", "Outlet 1", area_id=None, parent_device_id="d-parent",
        name_by_user="Outlet 1")
    result = _build_overview(
        monkeypatch, devices=[parent], children=[child], areas=_areas())

    card = _card(result, "d-child")
    assert card["area_id"] == ""
    assert card["room"] == ""
    assert card["area_inherited"] is False


def test_child_with_missing_parent_does_not_crash_or_invent_area(monkeypatch):
    child = _ChildNoMeta(
        "d-child", "Outlet 1", area_id=None, parent_device_id="d-missing",
        name_by_user="Outlet 1")
    result = _build_overview(
        monkeypatch, devices=[], children=[child], areas=_areas())

    card = _card(result, "d-child")
    assert card["area_id"] == ""
    assert card["room"] == ""
    assert card["area_inherited"] is False
    # 展示字段仍从父设备不可得时安全退化。
    assert card["manufacturer"] == ""
    assert card["model"] == ""


def test_old_ha_without_child_container_is_unchanged(monkeypatch):
    """旧 HA：没有 child_devices，主设备行为、字段语义保持原样。"""
    parent = _main_device("d-parent", "Power Strip", area_id="area_print")
    result = _build_overview(
        monkeypatch, devices=[parent], children=[], areas=_areas())

    card = _card(result, "d-parent")
    assert card["area_id"] == "area_print"
    assert card["room"] == "3d 打印"
    assert card["area_inherited"] is False


# ── 2. 写侧：子设备走 child API，主设备走主 API ──────────────────────


class _Registry202612:
    """HA 2026.12 设备注册表替身：子设备在独立容器，主设备 API 拒绝子设备。"""

    def __init__(self, main_devices=(), child_devices=(),
                 *, async_get_children=True):
        self.devices = {device.id: device for device in main_devices}
        self.child_devices = list(child_devices)
        self.main_updates = []
        self.child_updates = []
        self._async_get_children = async_get_children

    def async_get(self, device_id):
        if device_id in self.devices:
            return self.devices[device_id]
        if self._async_get_children:
            for child in self.child_devices:
                if child.id == device_id:
                    return child
        return None

    def async_update_device(self, device_id, **kwargs):
        if any(child.id == device_id for child in self.child_devices):
            raise AssertionError("子设备不能调用 async_update_device")
        self.main_updates.append((device_id, kwargs))

    def async_update_child_device(self, device_id, **kwargs):
        if device_id in self.devices:
            raise AssertionError("主设备不能调用 async_update_child_device")
        self.child_updates.append((device_id, kwargs))


class _OldRegistry:
    """旧 HA/旧测试替身：没有 child_devices，也没有子设备写 API。"""

    def __init__(self, devices):
        self.devices = {device.id: device for device in devices}
        self.main_updates = []

    def async_get(self, device_id):
        return self.devices.get(device_id)

    def async_update_device(self, device_id, **kwargs):
        self.main_updates.append((device_id, kwargs))


class _ChildNoApiRegistry(_OldRegistry):
    """畸形/过渡环境：已有子设备，但注册表没有 async_update_child_device。"""

    def __init__(self, devices, children):
        super().__init__(devices)
        self.child_devices = list(children)
        self.children = list(children)


def _area_registry():
    return _Areas({
        "meeting": _area("会议室"),
        "living": _area("客厅"),
    })


def _install_registries(monkeypatch, registry, areas):
    monkeypatch.setattr(device_mod, "async_get", lambda _h: registry)
    monkeypatch.setattr(area_mod, "async_get", lambda _h: areas)


def _child(device_id="d-child", *, area_id=None, parent="d-parent"):
    return _ChildNoMeta(
        device_id, "Outlet 1", area_id=area_id, parent_device_id=parent,
        name_by_user="Outlet 1")


def _main(device_id="d-main"):
    return SimpleNamespace(id=device_id, area_id=None)


async def _set_area(device_id, area_id):
    await svc_mod.handle_set_device_area(
        SimpleNamespace(),
        SimpleNamespace(data={"device_id": device_id, "area_id": area_id}),
    )


@pytest.mark.asyncio
async def test_child_save_room_calls_child_api_and_not_main_api(monkeypatch):
    child = _child(area_id=None)
    registry = _Registry202612(
        main_devices=[_main("d-main"), _main("d-parent")], child_devices=[child])
    _install_registries(monkeypatch, registry, _area_registry())

    await _set_area("d-child", "meeting")

    assert registry.child_updates == [("d-child", {"area_id": "meeting"})]
    assert registry.main_updates == []


@pytest.mark.asyncio
async def test_child_save_room_found_via_child_container_when_async_get_misses(
        monkeypatch):
    """替身 async_get 只认主设备时，仍按 child_devices 找到并走 child API。"""
    child = _child(area_id=None)
    registry = _Registry202612(
        main_devices=[_main("d-main")], child_devices=[child],
        async_get_children=False)
    _install_registries(monkeypatch, registry, _area_registry())

    await _set_area("d-child", "meeting")

    assert registry.child_updates == [("d-child", {"area_id": "meeting"})]
    assert registry.main_updates == []


@pytest.mark.asyncio
@pytest.mark.parametrize("raw_area", ["", None])
async def test_child_clear_area_uses_child_api_and_none(monkeypatch, raw_area):
    child = _child(area_id="meeting")
    registry = _Registry202612(
        main_devices=[_main("d-parent")], child_devices=[child])
    _install_registries(monkeypatch, registry, _area_registry())

    await _set_area("d-child", raw_area)

    # 清空只清子设备自己的 area_id；之后 HA 会重新继承父区域，不是假成功。
    assert registry.child_updates == [("d-child", {"area_id": None})]
    assert registry.main_updates == []


@pytest.mark.asyncio
async def test_child_invalid_area_is_rejected_without_any_write(monkeypatch):
    child = _child(area_id=None)
    registry = _Registry202612(
        main_devices=[_main("d-parent")], child_devices=[child])
    _install_registries(monkeypatch, registry, _area_registry())

    with pytest.raises(svc_mod.ServiceValidationError):
        await _set_area("d-child", "no-such-area")

    assert registry.child_updates == []
    assert registry.main_updates == []


@pytest.mark.asyncio
async def test_main_device_still_uses_async_update_device(monkeypatch):
    registry = _Registry202612(
        main_devices=[_main("d-main")], child_devices=[_child()])
    _install_registries(monkeypatch, registry, _area_registry())

    await _set_area("d-main", "meeting")

    assert registry.main_updates == [("d-main", {"area_id": "meeting"})]
    assert registry.child_updates == []


@pytest.mark.asyncio
async def test_child_update_error_is_wrapped_as_service_validation_error(monkeypatch):
    child = _child(area_id=None)
    registry = _Registry202612(
        main_devices=[_main("d-parent")], child_devices=[child])

    def _boom(device_id, **kwargs):
        raise RuntimeError("registry exploded")

    registry.async_update_child_device = _boom
    _install_registries(monkeypatch, registry, _area_registry())

    with pytest.raises(svc_mod.ServiceValidationError, match="设置房间失败"):
        await _set_area("d-child", "meeting")
    assert registry.main_updates == []


# ── 3. 旧环境兼容：不存在的子设备保持旧行为，存在却缺 API 明确报错 ──


@pytest.mark.asyncio
async def test_old_registry_main_device_keeps_old_behavior(monkeypatch):
    registry = _OldRegistry([_main("d-main")])
    _install_registries(monkeypatch, registry, _area_registry())

    await _set_area("d-main", "meeting")
    assert registry.main_updates == [("d-main", {"area_id": "meeting"})]

    await _set_area("d-main", "")
    assert registry.main_updates[-1] == ("d-main", {"area_id": None})


@pytest.mark.asyncio
async def test_child_on_registry_without_child_api_fails_loudly(monkeypatch):
    child = _child(area_id=None)
    registry = _ChildNoApiRegistry([_main("d-parent")], [child])
    _install_registries(monkeypatch, registry, _area_registry())

    with pytest.raises(svc_mod.ServiceValidationError) as excinfo:
        await _set_area("d-child", "meeting")

    assert "async_update_child_device" in str(excinfo.value) or (
        "不支持" in str(excinfo.value))
    # 绝不能退回主设备 API 制造“保存成功”的假象。
    assert registry.main_updates == []


@pytest.mark.asyncio
async def test_unknown_device_is_still_rejected(monkeypatch):
    registry = _OldRegistry([_main("d-main")])
    _install_registries(monkeypatch, registry, _area_registry())

    with pytest.raises(svc_mod.ServiceValidationError):
        await _set_area("d-missing", "meeting")
    assert registry.main_updates == []
