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
