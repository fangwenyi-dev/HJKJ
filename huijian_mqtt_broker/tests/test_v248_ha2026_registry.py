"""v2.4.8：HA 2026.12 的两个注册表形态变更——区域名单恒空、子设备整台消失。

现场（2026-12-18，HA 2026.12.2）两处同时坏，且**互不相干**：
  1) `/ha_overview` 的 `areas` 恒为空（HA 有 10 个区域，接口返回 0）；
  2) 103 台设备里只出 11 张卡，「3d 打印」区域里唯一的可显示设备（ZHA 两路
     开关拆出的两个 Channel）整台不见。

根因（HA 核心源码 + 现场反证双向坐实）：
  · `AreaRegistry.areas` 自 2026.12 起是 `AreaRegistryItems`
    （`BaseRegistryItems(UserDict)`），**不是 `dict` 子类**。原实现
    `isinstance(areas, dict)` 恒 False → 直接 `return []`。
  · `DeviceRegistry.devices` 只是**主设备**的（已弃用）视图；子设备是
    `ChildDeviceEntry`，放在独立的 `device_registry.child_devices` 里。
    只读 `.devices` ⇒ 子设备永不进面板。

反证记录（把两个形态开关拨一遍，用现场真实注册表重放）：
  主设备 only + areas=dict          -> devices=11 areas=10
  主设备 only + areas=非 dict       -> devices=11 areas=0     ← 与现场一致
  主+子设备   + areas=dict          -> devices=13 areas=10
  主+子设备   + areas=非 dict       -> devices=13 areas=0     （修好后应到此）
"""
from collections import UserDict
from types import MappingProxyType, SimpleNamespace

from custom_components.window_controller_gateway import api as api_mod
from custom_components.window_controller_gateway import ha_overview as ho_mod
from custom_components.window_controller_gateway.api import _ha_area_names


# ── 注册表替身 ────────────────────────────────────────────────────────

class _Areas(UserDict):
    """等价于 HA 2026.12 的 AreaRegistryItems：UserDict 包装，不是 dict。"""


def _area(area_id, name):
    return SimpleNamespace(area_id=area_id, name=name)


def _registry_state(areas_container):
    reg = SimpleNamespace()
    reg.areas = areas_container

    def _get(area_id):
        values = (
            list(areas_container.values())
            if hasattr(areas_container, "values") else list(areas_container))
        for entry in values:
            if getattr(entry, "area_id", None) == area_id:
                return entry
        return None

    reg.async_get_area = _get
    return reg


def _device(device_id, name, *, area_id=None, name_by_user=None,
            manufacturer=None, model=None, entry_type=None, disabled_by=None,
            parent_device_id=None, identifiers=()):
    return SimpleNamespace(
        id=device_id, name=name, name_by_user=name_by_user, area_id=area_id,
        manufacturer=manufacturer, model=model, entry_type=entry_type,
        disabled_by=disabled_by, via_device_id=None,
        identifiers=list(identifiers), parent_device_id=parent_device_id)


class _ChildNoMeta:
    """等价于 ChildDeviceEntry：**没有** manufacturer/model/entry_type。"""

    __slots__ = ("id", "name", "name_by_user", "area_id", "disabled_by",
                 "identifiers", "parent_device_id")

    def __init__(self, device_id, name, *, area_id, parent_device_id,
                 name_by_user=None, identifiers=()):
        self.id = device_id
        self.name = name
        self.name_by_user = name_by_user
        self.area_id = area_id
        self.disabled_by = None
        self.identifiers = list(identifiers)
        self.parent_device_id = parent_device_id


def _entity(entity_id, device_id, platform="demo"):
    return SimpleNamespace(
        entity_id=entity_id, domain=entity_id.split(".", 1)[0],
        device_id=device_id, platform=platform, disabled_by=None,
        entity_category=None, unique_id=entity_id)


class _State:
    def __init__(self, entity_id, state, attributes=None):
        self.entity_id = entity_id
        self.state = state
        self.attributes = attributes or {}


class _States:
    def __init__(self, states):
        self._s = {s.entity_id: s for s in states}

    def get(self, entity_id):
        return self._s.get(entity_id)

    def async_all(self):
        return list(self._s.values())


def _run(monkeypatch, *, devices, children, entities, states, areas_container):
    reg = _registry_state(areas_container)
    dev_reg = SimpleNamespace(devices=devices, child_devices=children)
    ent_reg = SimpleNamespace(entities={e.entity_id: e for e in entities})
    hass = SimpleNamespace(states=_States(states), data={})
    # v2.5.3（审计 C）：构建器搬去 ha_overview
    monkeypatch.setattr(ho_mod, "_room_registry", lambda _h: reg)
    monkeypatch.setattr(api_mod.dr, "async_get", lambda _h: dev_reg)
    monkeypatch.setattr(api_mod.er, "async_get", lambda _h: ent_reg)
    return api_mod._build_ha_overview(hass)


# ── 1. 区域名单：三种容器形态都要读得出来 ─────────────────────────────

def test_area_names_from_userdict_like_ha_202612():
    """HA 2026.12 的 AreaRegistryItems（UserDict）必须能读出区域名。"""
    container = _Areas({a.area_id: a for a in (_area("k", "客厅"), _area("b", "卧室"))})
    assert _ha_area_names(_registry_state(container)) == ["客厅", "卧室"]


def test_area_names_from_plain_dict_and_mappingproxy():
    entries = [_area("a", "客厅"), _area("b", "3d 打印")]
    raw = {e.area_id: e for e in entries}
    assert _ha_area_names(_registry_state(dict(raw))) == ["客厅", "3d 打印"]
    assert _ha_area_names(_registry_state(MappingProxyType(raw))) == ["客厅", "3d 打印"]


def test_area_names_handles_missing_registry():
    assert _ha_area_names(None) == []
    assert _ha_area_names(SimpleNamespace()) == []


# ── 2. 子设备必须进目录，且不重复 ─────────────────────────────────────

def _fixture(monkeypatch, *, with_children=True, children_container="list"):
    parent = _device("d-parent", "_TZE200 TS0601", area_id="3d_da_yin",
                     manufacturer="Tuya", model="TS0601")
    main_light = _device("d-main-light", "客厅射灯", area_id="ke_ting",
                         manufacturer="Tuya", model="Light controller")
    children = [
        _ChildNoMeta("d-ch1", "Channel 1", area_id="3d_da_yin",
                     parent_device_id="d-parent", name_by_user="打印灯"),
        _ChildNoMeta("d-ch2", "Channel 2", area_id="3d_da_yin",
                     parent_device_id="d-parent", name_by_user="覆膜"),
    ] if with_children else []
    if children_container == "mapping":
        # v2.5.7：HA 若把 child_devices 做成 Mapping（id→entry），必须取 values
        children = {child.id: child for child in children}
    elif children_container == "none":
        children = None
    entities = [
        _entity("light.ke_ting", "d-main-light"),
        _entity("select.mode", "d-parent"),
        _entity("light.ch1", "d-ch1"),
        _entity("light.ch2", "d-ch2"),
    ]
    states = [
        _State("light.ke_ting", "off", {"friendly_name": "客厅射灯"}),
        _State("select.mode", "Off", {"friendly_name": "模式"}),
        _State("light.ch1", "off", {"friendly_name": "打印灯"}),
        _State("light.ch2", "on", {"friendly_name": "覆膜"}),
    ]
    container = _Areas({
        "3d_da_yin": _area("3d_da_yin", "3d 打印"),
        "ke_ting": _area("ke_ting", "客厅"),
    })
    return _run(monkeypatch, devices=[parent, main_light], children=children,
                entities=entities, states=states, areas_container=container)


def test_child_devices_from_new_container_are_rendered(monkeypatch):
    """HA 2026.12：子设备在 child_devices 里，必须出现在目录（现场那两台灯）。"""
    result = _fixture(monkeypatch)
    names = [d["name"] for d in result["devices"]]
    assert "打印灯" in names and "覆膜" in names, names
    cards = {d["name"]: d for d in result["devices"]}
    assert cards["打印灯"]["room"] == "3d 打印"
    assert cards["打印灯"]["domain"] == "light"
    assert cards["覆膜"]["on"] is True


def test_child_device_borrows_meta_from_parent(monkeypatch):
    """子设备没有 manufacturer/model：展示面从父设备借，且不得抛 AttributeError。"""
    result = _fixture(monkeypatch)
    card = next(d for d in result["devices"] if d["name"] == "打印灯")
    assert card["manufacturer"] == "Tuya"
    assert card["model"] == "TS0601"


def test_area_list_now_contains_the_new_area(monkeypatch):
    """区域名单不再是空数组——这是"新建区域不出现"的根因所在。"""
    result = _fixture(monkeypatch)
    assert result["areas"] == ["3d 打印", "客厅"]


def test_old_registry_without_child_container_is_unchanged(monkeypatch):
    """旧 HA（没有 child_devices 容器）行为不变。"""
    result = _fixture(monkeypatch, with_children=False)
    names = [d["name"] for d in result["devices"]]
    assert "打印灯" not in names
    assert "客厅射灯" in names


# ── 3. child_devices 容器形态：list / Mapping / None / 异常（v2.5.7） ────
#
# 隐患：旧实现只有 `list(children)`。若 HA 把该容器做成 Mapping（id→entry），
# list() 拿到的是**字符串键**，`getattr(child, "id", None)` 为 None ⇒ 子设备
# 在目录里整体消失（现场 ZHA 两路开关的两张卡再次丢失）。这里把四种形态钉死。

def _child_registry(children):
    return SimpleNamespace(child_devices=children)


def _kids():
    return [
        _ChildNoMeta("d-ch1", "Channel 1", area_id="3d_da_yin",
                     parent_device_id="d-parent", name_by_user="打印灯"),
    ]


def test_iter_child_devices_list_form_is_unchanged():
    kids = _kids()
    assert ho_mod._iter_child_devices(_child_registry(kids)) == kids


def test_iter_child_devices_mapping_form_uses_values():
    """dict / UserDict（HA 的 BaseRegistryItems 同款）：取 values，不是键。"""
    kid = _kids()[0]
    assert ho_mod._iter_child_devices(_child_registry({kid.id: kid})) == [kid]
    assert ho_mod._iter_child_devices(_child_registry(_Areas({kid.id: kid}))) == [kid]


def test_iter_child_devices_none_and_missing_attribute():
    assert ho_mod._iter_child_devices(_child_registry(None)) == []
    assert ho_mod._iter_child_devices(SimpleNamespace()) == []


def test_iter_child_devices_broken_container_returns_empty():
    class _IterBoom:
        def __iter__(self):
            raise RuntimeError("boom")

    class _ValuesBoom:
        def values(self):
            raise RuntimeError("boom")

    assert ho_mod._iter_child_devices(_child_registry(_IterBoom())) == []
    assert ho_mod._iter_child_devices(_child_registry(_ValuesBoom())) == []
    assert ho_mod._iter_child_devices(_child_registry(42)) == []


def test_child_devices_mapping_container_is_rendered_in_overview(monkeypatch):
    """Mapping 形态下子设备必须仍被纳入 overview（不能整台消失）。"""
    result = _fixture(monkeypatch, children_container="mapping")
    cards = {d["name"]: d for d in result["devices"]}
    assert "打印灯" in cards and "覆膜" in cards, list(cards)
    assert cards["打印灯"]["room"] == "3d 打印"
    assert cards["打印灯"]["domain"] == "light"
    assert cards["打印灯"]["manufacturer"] == "Tuya"
    assert cards["覆膜"]["on"] is True


def test_child_devices_none_container_is_rendered_as_before(monkeypatch):
    result = _fixture(monkeypatch, children_container="none")
    names = [d["name"] for d in result["devices"]]
    assert "打印灯" not in names and "覆膜" not in names
    assert "客厅射灯" in names
