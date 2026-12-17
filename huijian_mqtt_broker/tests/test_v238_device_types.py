"""v2.3.8：把「动作白名单早就有、发现层却从不产出」的设备类型一次补齐。

用户报障（2026-12-17）：「加载项那边还有什么内容没和小程序同步过来，一次性全部
添加好，如窗帘、开关等，智能家居需要用到的」。

根因：`ha_bridge._ACTIONS` 早就支持 cover/lock/switch/fan/input_boolean/button，
但 `api._ha_primary_type` 只认 voice/keypad/climate/light/media_player/sensor ——
这六类之外的设备**在发现阶段就被丢掉**，两端界面自然都看不见（Web 面板同源，
一样缺）。本文件钉住新增七类的发现、优先级与载荷字段。

契约：
1. 新增 cover/switch/lock/fan/input_boolean/button/binary_sensor 七类可被发现。
2. 多实体设备按主实体优先：灯带开关→灯、锁带门磁→锁、风扇带灯→灯（不改变既有口径）。
3. 载荷缺键不编：没有 current_position 就是 None + supports_position=False。
4. binary_sensor 的文案在加载项归一（device_class → 人类可读），前端不存第二份表。
5. 排除平台（hassio/sun/mobile_app 等）仍然一个都不放行。
"""
from types import SimpleNamespace

from custom_components.window_controller_gateway import api as api_mod
from custom_components.window_controller_gateway import ha_bridge


class _AreaReg:
    def __init__(self, areas=None):
        self.areas = dict(areas or {})

    def async_get_area(self, area_id):
        return self.areas.get(area_id)


class _State:
    def __init__(self, entity_id, state, attributes=None):
        self.entity_id = entity_id
        self.state = state
        self.attributes = attributes or {}


class _States:
    def __init__(self, states):
        self._states = {s.entity_id: s for s in states}

    def get(self, entity_id):
        return self._states.get(entity_id)

    def async_all(self):
        return list(self._states.values())


def _device():
    return SimpleNamespace(
        id="d-1", name="设备", name_by_user=None, area_id=None,
        manufacturer="", model="", entry_type=None, disabled_by=None,
        via_device_id=None, identifiers=[],
    )


def _entity(entity_id, platform="demo"):
    return SimpleNamespace(
        entity_id=entity_id, domain=entity_id.split(".", 1)[0],
        device_id="d-1", platform=platform, disabled_by=None,
        entity_category=None, unique_id=entity_id,
    )


def _hass(states, platform="demo"):
    return SimpleNamespace(states=_States(states), data={}), [_entity(s.entity_id, platform) for s in states]


def _kind_of(states, platform="demo"):
    """直接问发现层：这台设备会被认成什么类型。"""
    hass, entities = _hass(states, platform)
    return api_mod._ha_primary_type(hass, entities)


def _payload(states, platform="demo"):
    hass, entities = _hass(states, platform)
    kind = api_mod._ha_primary_type(hass, entities)
    if kind is None:
        return None
    return api_mod._ha_device_payload(hass, _device(), entities, kind, _AreaReg())


# ── 1. 发现层：七类新设备都能被认出来 ────────────────────────────────

def test_new_domains_are_discovered():
    cases = {
        "cover.kitchen": ("closed", {}, "cover"),
        "switch.plug": ("on", {}, "switch"),
        "lock.front": ("locked", {}, "lock"),
        "fan.living": ("on", {}, "fan"),
        "input_boolean.guest": ("on", {}, "input_boolean"),
        "button.restart": ("2026-12-17T00:00:00", {}, "button"),
        "binary_sensor.door": ("off", {"device_class": "door"}, "binary_sensor"),
    }
    for eid, (state, attrs, expect) in cases.items():
        got = _kind_of([_State(eid, state, attrs)])
        assert got == expect, "%s 应认成 %s，实际 %s" % (eid, expect, got)


def test_priority_keeps_primary_entity():
    """多实体设备按主实体优先，不改变既有的灯/空调口径。"""
    # 灯带开关 → 认灯
    assert _kind_of([_State("light.a", "on"), _State("switch.a", "on")]) == "light"
    # 锁带门磁 → 认锁（门磁只是它的状态）
    assert _kind_of([_State("lock.a", "locked"), _State("binary_sensor.a", "off")]) == "lock"
    # 风扇带灯 → 认灯（既有行为，不为风扇抢走灯卡）
    assert _kind_of([_State("light.f", "on"), _State("fan.f", "on")]) == "light"
    # 窗帘带开关（部分电机提供开关实体）→ 认窗帘
    assert _kind_of([_State("cover.c", "open"), _State("switch.c", "on")]) == "cover"


def test_excluded_platforms_still_filtered():
    assert _kind_of([_State("switch.a", "on")], platform="hassio") is None
    assert _kind_of([_State("cover.a", "open")], platform="sun") is None


# ── 2. 载荷字段：够界面画，但缺键不编 ────────────────────────────────

def test_cover_payload_position_and_motion():
    moving = _payload([_State("cover.a", "opening", {"current_position": 35, "device_class": "curtain"})])
    assert moving["on"] is True and moving["moving"] is True
    assert moving["position"] == 35 and moving["supports_position"] is True
    assert moving["device_class"] == "curtain"
    closed = _payload([_State("cover.b", "closed", {"device_class": "shutter"})])
    assert closed["on"] is False and closed["supports_position"] is False
    assert closed["position"] is None, "没有 current_position 就不能编个 0 出来"
    # 脏位置（越界/非数）一律当没有
    dirty = _payload([_State("cover.c", "open", {"current_position": 999})])
    assert dirty["position"] is None and dirty["supports_position"] is False


def test_lock_payload_distinguishes_states():
    locked = _payload([_State("lock.a", "locked", {"battery_level": 88})])
    assert locked["locked"] is True and locked["lock_state"] == "locked"
    assert locked["battery"] == 88
    unlocked = _payload([_State("lock.b", "unlocked")])
    assert unlocked["locked"] is False
    jammed = _payload([_State("lock.c", "jammed")])
    assert jammed["locked"] is False and jammed["lock_state"] == "jammed"
    assert jammed["battery"] == -1, "没有电量就 -1，不兜 0"


def test_switch_and_input_boolean_payload():
    plug = _payload([_State("switch.p", "on", {"device_class": "outlet"})])
    assert plug["on"] is True and plug["device_class"] == "outlet"
    virtual = _payload([_State("input_boolean.g", "off")])
    assert virtual["on"] is False


def test_fan_payload_percentage():
    fan = _payload([_State("fan.a", "on", {"percentage": 60, "preset_mode": "auto"})])
    assert fan["on"] is True and fan["percentage"] == 60 and fan["preset_mode"] == "auto"
    bare = _payload([_State("fan.b", "off")])
    assert bare["percentage"] == -1, "不支持调速就是 -1，不画滑杆"


def test_binary_sensor_labels_by_device_class():
    door = _payload([_State("binary_sensor.d", "on", {"device_class": "door"})])
    assert door["on"] is True and door["value"] == "开" and door["kind_label"] == "门磁"
    water = _payload([_State("binary_sensor.w", "off", {"device_class": "moisture"})])
    assert water["value"] == "正常" and water["kind_label"] == "水浸"
    unknown = _payload([_State("binary_sensor.x", "on", {"device_class": "weird_thing"})])
    assert unknown["value"] == "触发" and unknown["kind_label"] == "感应器"


def test_button_payload_has_no_power_state():
    btn = _payload([_State("button.b", "2026-12-17T00:00:00")])
    assert btn["on"] is False, "按钮没有开合语义"


def test_unavailable_devices_report_offline():
    gone = _payload([_State("cover.x", "unavailable", {"current_position": 50})])
    assert gone["online"] is False and gone["on"] is False
    lock_gone = _payload([_State("lock.x", "unavailable")])
    assert lock_gone["locked"] is False, "离线门锁不能被显示成已上锁"


# ── 3. 动作层：新类型的控制都要能落地 ───────────────────────────────

def test_cover_actions_resolve():
    assert ha_bridge.resolve_call("cover.a", "open", None) == ("cover", "open_cover", {})
    assert ha_bridge.resolve_call("cover.a", "close", None) == ("cover", "close_cover", {})
    assert ha_bridge.resolve_call("cover.a", "stop", None) == ("cover", "stop_cover", {})
    assert ha_bridge.resolve_call("cover.a", "position", 40) == (
        "cover", "set_cover_position", {"position": 40})


def test_switch_lock_button_actions_resolve():
    assert ha_bridge.resolve_call("switch.a", "on", None) == ("switch", "turn_on", {})
    assert ha_bridge.resolve_call("switch.a", "toggle", None) == ("switch", "toggle", {})
    assert ha_bridge.resolve_call("lock.a", "lock", None) == ("lock", "lock", {})
    assert ha_bridge.resolve_call("lock.a", "unlock", None) == ("lock", "unlock", {})
    assert ha_bridge.resolve_call("button.a", "press", None) == ("button", "press", {})
    assert ha_bridge.resolve_call("input_boolean.a", "off", None) == (
        "input_boolean", "turn_off", {})


def test_fan_percentage_action():
    assert ha_bridge.resolve_call("fan.a", "percentage", 70) == (
        "fan", "set_percentage", {"percentage": 70})
    assert ha_bridge.resolve_call("fan.a", "percentage", "abc") is None
    assert ha_bridge.resolve_call("fan.a", "percentage", 150) is None
    assert ha_bridge.resolve_call("fan.a", "percentage", None) is None


# ── 4. 媒体入口：必须挑能力最全的实体，而不是注册表第一个 ──────────────

def _media_entities(specs):
    """specs: [(entity_id, state, features, extra_attrs)] → (hass, entities)"""
    states = []
    entities = []
    for eid, state, features, extra in specs:
        attrs = {"friendly_name": eid, "supported_features": features}
        attrs.update(extra or {})
        states.append(_State(eid, state, attrs))
        entities.append(_entity(eid, "xiaomi_miot"))
    return SimpleNamespace(states=_States(states), data={}), entities


def test_media_entity_prefers_richest_features():
    """小米这类集成一台音箱多个 media_player：必须挑能力最全的（用户截图根因）。"""
    hass, entities = _media_entities([
        ("media_player.xiaomi_l05c_2127_play_control", "idle", 4 | 16 | 32, {}),
        ("media_player.xiaomi_l05c_2127", "playing",
         4 | 8 | 16 | 32 | 2048 | 32768 | 262144, {}),
    ])
    assert api_mod._ha_media_entity(hass, entities).entity_id == \
        "media_player.xiaomi_l05c_2127"


def test_media_entity_prefers_main_entity_on_tie():
    """能力位相同时，让位给不带 _play_control 后缀的主实体。"""
    hass, entities = _media_entities([
        ("media_player.speaker_play_control", "playing", 16 | 32, {}),
        ("media_player.speaker", "playing", 16 | 32, {}),
    ])
    assert api_mod._ha_media_entity(hass, entities).entity_id == "media_player.speaker"


def test_media_payload_uses_richest_entity():
    hass, entities = _media_entities([
        ("media_player.x_play_control", "idle", 4, {}),
        ("media_player.x", "playing", 16 | 32 | 32768,
         {"media_title": "海阔天空", "shuffle": True}),
    ])
    payload = api_mod._ha_device_payload(
        hass, _device(), entities, "media_player", _AreaReg())
    assert payload["entity_id"] == "media_player.x", "又挑中能力子集实体了"
    assert payload["can_shuffle"] is True
    assert payload["can_prev"] is True and payload["can_next"] is True


def test_media_entity_handles_missing_features():
    """没有 supported_features 的老集成：仍要选出实体（不能返回 None 丢卡）。"""
    hass, entities = _media_entities([
        ("media_player.old", "playing", 0, {}),
    ])
    assert api_mod._ha_media_entity(hass, entities).entity_id == "media_player.old"


# ── 5. 能力位前置拦截：注定被 HA 拒的媒体动作不发出去 ─────────────────

def test_media_action_gate_blocks_unsupported():
    snap = {"devices": [{"entity_id": "media_player.pc", "domain": "media_player",
                         "can_shuffle": False, "can_repeat": True}]}
    assert ha_bridge.media_action_allowed(snap, "media_player.pc", "shuffle") is False
    assert ha_bridge.media_action_allowed(snap, "media_player.pc", "repeat") is True
    # 缺字段 / 非媒体 / 不在快照 → 一律放行（不改变既有行为）
    assert ha_bridge.media_action_allowed({}, "media_player.pc", "shuffle") is True
    assert ha_bridge.media_action_allowed(
        {"devices": [{"entity_id": "light.a", "domain": "light"}]},
        "light.a", "shuffle") is True
    assert ha_bridge.media_action_allowed(snap, "media_player.other", "shuffle") is True


def test_media_action_gate_covers_all_feature_gates():
    """七个能力位动作都要有闸（防只挡 shuffle 漏掉 source/volume）。"""
    for action, gate in ha_bridge._MEDIA_FEATURE_GATES.items():
        snap = {"devices": [{"entity_id": "media_player.pc", "domain": "media_player",
                             gate: False}]}
        assert ha_bridge.media_action_allowed(snap, "media_player.pc", action) is False, action


def test_async_control_rejects_gated_media_action(monkeypatch):
    """被闸挡掉的调用不能走到 HA 服务（否则又变成一条红色报错）。"""
    import asyncio

    calls = []

    class _Services:
        async def async_call(self, *args, **kwargs):
            calls.append((args, kwargs))

    hass = SimpleNamespace(states=_States([]), data={}, services=_Services())
    snap = {"devices": [{"entity_id": "media_player.pc", "domain": "media_player",
                         "can_shuffle": False}]}
    monkeypatch.setattr(ha_bridge, "build_snapshot", lambda *a, **k: snap)
    ok, msg = asyncio.run(ha_bridge.async_control(hass, "media_player.pc", "shuffle", True))
    assert (ok, msg) == (False, "unsupported action")
    assert calls == [], "被闸挡掉的调用仍然发给了 HA"


def test_async_control_allows_supported_media_action(monkeypatch):
    import asyncio

    calls = []

    class _Services:
        async def async_call(self, *args, **kwargs):
            calls.append((args, kwargs))

    hass = SimpleNamespace(states=_States([]), data={}, services=_Services())
    snap = {"devices": [{"entity_id": "media_player.pc", "domain": "media_player",
                         "can_shuffle": True}]}
    monkeypatch.setattr(ha_bridge, "build_snapshot", lambda *a, **k: snap)
    ok, msg = asyncio.run(ha_bridge.async_control(hass, "media_player.pc", "shuffle", True))
    assert ok is True and msg == ""
    assert len(calls) == 1
