"""v2.4.6：新建设备/新加区域在 Web 面板不出现——根因在发现层。

`_ha_primary_type()` 末尾原来只有 `_HA_OTHER_DOMAINS` 白名单内的域才归 `other`，
其余一律 `return None` ⇒ `_build_ha_overview` 里 `if kind is None: continue` 把这台
设备整台丢掉。于是"新加的设备只要域不在白名单"就永远不出现，它所在的新区域也没有
房间 tab（房间栏只列有设备的房间），表现为"设备和区域都不同步"——而且**手动刷新
也没用**，因为响应里本来就没有。

修法：未知域只要有业务域（排除 _HA_IGNORE_ONLY_DOMAINS 里的系统/自动化概念），
一律归 `other` 以只读卡出现。
"""
from types import SimpleNamespace

from custom_components.window_controller_gateway import api as api_mod
from custom_components.window_controller_gateway import ha_overview as ho_mod
from custom_components.window_controller_gateway.api import (
    _HA_IGNORE_ONLY_DOMAINS,
    _ha_primary_type,
)


def _entity(entity_id: str, platform: str = "demo_integration"):
    """最小实体替身：注册表条目只被读到这些字段。"""
    return SimpleNamespace(
        entity_id=entity_id,
        platform=platform,
        disabled_by=None,
        entity_category=None,
        device_id="dev-1",
    )


def _hass():
    # 这些用例都不走 sensor 分支，state 表给空即可
    return SimpleNamespace(states=SimpleNamespace(get=lambda _eid: None))


def test_unknown_domain_device_is_not_dropped():
    """新集成的自定义域（text）必须归 other，而不是整台消失。"""
    kind = _ha_primary_type(_hass(), [_entity("text.whatever")])
    assert kind == "other", "未知业务域仍被丢弃 —— 新建设备不会出现在面板"


def test_unknown_mixed_with_ignored_still_visible():
    """text + update 混在一台设备上：有业务域就显示。"""
    kind = _ha_primary_type(_hass(), [_entity("text.a"), _entity("update.b")])
    assert kind == "other"


def test_system_only_devices_stay_hidden():
    """只有 update / 自动化 / 场景这类系统概念，不占设备卡。"""
    for eid in ("update.x", "automation.y", "scene.z", "script.w"):
        assert _ha_primary_type(_hass(), [_entity(eid)]) is None, eid


def test_scene_not_double_counted():
    """场景有独立横栏，不能被 other 兜底再吞一次。"""
    assert "scene" in _HA_IGNORE_ONLY_DOMAINS
    assert "script" in _HA_IGNORE_ONLY_DOMAINS


def test_known_domains_unchanged():
    """既有白名单行为不得回归。"""
    assert _ha_primary_type(_hass(), [_entity("light.kitchen")]) == "light"
    assert _ha_primary_type(_hass(), [_entity("switch.plug")]) == "switch"
    assert _ha_primary_type(_hass(), [_entity("humidifier.h")]) == "other"


# ─────────────────────────────────────────────────────────────────────────────
# v2.4.7：端到端（分类 → 载荷 → overview）。上面那条只钉了**分类层**，于是
# 2.4.6 的"未知域归 other"在载荷层被第二次丢弃也照样全绿——用户实测仍然看不到
# 新设备。这一节把链路走完，钉住"分类说 other ⇒ 面板上真有一张 other 卡"。
# ─────────────────────────────────────────────────────────────────────────────


class _AreaReg:
    def __init__(self, areas):
        self.areas = dict(areas)

    def async_get_area(self, area_id):
        return self.areas.get(area_id)


class _DeviceReg:
    def __init__(self, devices):
        self.devices = list(devices)


class _EntityReg:
    def __init__(self, entities):
        self.entities = {entity.entity_id: entity for entity in entities}


class _State:
    def __init__(self, entity_id, state, attributes=None):
        self.entity_id = entity_id
        self.state = state
        self.attributes = attributes or {}


class _States:
    def __init__(self, states):
        self._states = {state.entity_id: state for state in states}

    def get(self, entity_id):
        return self._states.get(entity_id)

    def async_all(self):
        return list(self._states.values())


def _overview(monkeypatch, entity_ids, *, area=None, device_name="新设备"):
    """一台设备 + 若干实体，走完整的 _build_ha_overview。"""
    areas = {"area_new": SimpleNamespace(name=area)} if area else {}
    device = SimpleNamespace(
        id="dev-new", name=device_name, name_by_user=None,
        area_id="area_new" if area else None,
        manufacturer="新厂商", model="new-model",
        entry_type=None, disabled_by=None, via_device_id=None, identifiers=[],
    )
    entities = [
        SimpleNamespace(
            entity_id=eid, domain=eid.split(".", 1)[0], device_id="dev-new",
            platform="demo_integration", disabled_by=None,
            entity_category=None, unique_id=eid,
        )
        for eid in entity_ids
    ]
    states = [
        _State(eid, "on" if "update" not in eid else "2026-12-18T00:00:00+00:00",
               {"friendly_name": eid})
        for eid in entity_ids
    ]
    hass = SimpleNamespace(states=_States(states), data={})
    # v2.5.3（审计 C）：构建器搬去 ha_overview
    monkeypatch.setattr(ho_mod, "_room_registry", lambda _h: _AreaReg(areas))
    monkeypatch.setattr(api_mod.dr, "async_get", lambda _h: _DeviceReg([device]))
    monkeypatch.setattr(api_mod.er, "async_get", lambda _h: _EntityReg(entities))
    return api_mod._build_ha_overview(hass)


def test_unknown_domain_device_survives_the_whole_pipeline(monkeypatch):
    """分类给 other 之后，载荷层不许再把它丢掉（2.4.6 的真实缺口）。"""
    result = _overview(monkeypatch, ["text.wifi_name"])
    names = [d["name"] for d in result["devices"]]
    assert names == ["新设备"], "新设备在载荷层被丢弃 ⇒ 面板永远看不到（分类层白改）"
    card = result["devices"][0]
    assert card["domain"] == "other"
    assert card["readonly"] is True, "兜底卡必须只读"
    assert card["value"] == "on", "兜底卡的值应是 HA 状态原样，不做猜测性翻译"


def test_unknown_domain_device_carries_its_new_area(monkeypatch):
    """新设备落在新区域：区域名要随载荷下发，房间 tab 才有据可依。"""
    result = _overview(monkeypatch, ["camera.front"], area="书房")
    assert result["areas"] == ["书房"], "新区域没有出现在 areas 里"
    assert result["devices"][0]["room"] == "书房"


def test_system_only_device_still_absent_from_overview(monkeypatch):
    """只有 update 的设备仍不占卡（兜底不能把系统件放进来）。"""
    result = _overview(monkeypatch, ["update.firmware"])
    assert result["devices"] == []


def test_ignored_domain_skipped_even_when_mixed(monkeypatch):
    """text + update 混在一台设备：取 text 那张，不取 update。"""
    result = _overview(monkeypatch, ["update.firmware", "date.stamp"])
    assert len(result["devices"]) == 1
    assert result["devices"][0]["entity_id"] == "date.stamp"


def test_sensor_only_device_stays_out_of_the_device_list(monkeypatch):
    """只有读数的设备（桥/协调器的 LQI、RSSI、电量）不占设备卡。

    这类值是**诊断读数**，不是一台能开的设备；环境类 sensor 另有 chip 通道。
    用户点报的对象是"新加的设备没出现"，不能靠把所有诊断读数都塞进设备栏来凑。
    """
    result = _overview(monkeypatch, ["sensor.bridge_lqi"])
    assert result["devices"] == [], "纯读数设备不该占卡（会把 bridge 全部放出来）"


def test_sensor_mixed_with_device_domain_picks_the_device_face(monkeypatch):
    """读数 + 设备面混在一台设备：卡片用设备面实体，不顶着一条 LQI。"""
    result = _overview(monkeypatch, ["sensor.bridge_lqi", "text.ssid"])
    assert len(result["devices"]) == 1
    assert result["devices"][0]["entity_id"] == "text.ssid"
