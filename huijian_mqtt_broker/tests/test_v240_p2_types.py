"""v2.4.0：把「看得见」补齐到 input_*/script/安防面板。

根因（2026-12-17 端到端审计）：
1. `input_number` / `input_select` / `input_text` / `counter` / `timer` 是**独立的 HA 域**，
   不是 `number`/`select` 的别名；上一版 other 兜底只列了后者，于是"输入数值/下拉/
   计数器/定时器"这类辅助实体在小程序与 Web 里**完全看不见**。
2. `script.*` 从来没进过场景栏（只收 scene.* 与 input_button.*），而 ha_bridge 的
   动作白名单早就支持 script.turn_on —— 脚本在小程序里既看不见也跑不了。
3. `alarm_control_panel` 既不在十类白名单、也进不了兜底（兜底只收已知只读域），
   安防面板完全消失。

边界：安防只读。HA 的 arm/disarm 多数要 code，小程序没有也不该有传码通道；
硬发只会得到 "code required" 的失败回执，所以这一版给"看得见、看得懂"。
"""
from types import SimpleNamespace

from custom_components.window_controller_gateway import api as api_mod
from custom_components.window_controller_gateway import ha_bridge


# ── 通用假件（与 test_v230_ha_overview 同形） ────────────────────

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


def _device(device_id, name, area_id=None):
    return SimpleNamespace(
        id=device_id, name=name, name_by_user=None, area_id=area_id,
        manufacturer="", model="", entry_type=None, disabled_by=None,
        via_device_id=None, identifiers=[],
    )


def _entity(entity_id, device_id, platform="demo"):
    return SimpleNamespace(
        entity_id=entity_id, domain=entity_id.split(".", 1)[0],
        device_id=device_id, platform=platform, disabled_by=None,
        entity_category=None, unique_id=entity_id,
    )


def _kind_of(states, entities=None):
    hass = SimpleNamespace(states=_States(states), data={})
    ents = entities or [_entity(state.entity_id, "d-1") for state in states]
    return api_mod._ha_primary_type(hass, ents)


def _payload(states):
    hass = SimpleNamespace(states=_States(states), data={})
    entities = [_entity(state.entity_id, "d-1") for state in states]
    kind = api_mod._ha_primary_type(hass, entities)
    if kind is None:
        return None
    return api_mod._ha_device_payload(
        hass, _device("d-1", "设备"), entities, kind, _AreaReg({}))


# ── 1. input_* 辅助实体不再隐身 ─────────────────────────────────

def test_input_domains_fall_back_to_other():
    for entity_id in (
        "input_number.li_du", "input_select.chang_jing", "input_text.liu_yan",
        "counter.ci_shu", "timer.dao_ji_shi", "number.ge_ding",
    ):
        assert _kind_of([_State(entity_id, "3")]) == "other", entity_id


def test_input_number_payload_is_readonly_with_value():
    payload = _payload([_State("input_number.li_du", "42")])
    assert payload["readonly"] is True
    assert payload["value"] == "42"
    assert payload["kind_label"] == "数值输入", payload["kind_label"]


# ── 2. 安防面板：可见、文案归一、只读 ───────────────────────────

def test_alarm_panel_is_discovered():
    assert _kind_of([_State("alarm_control_panel.da_men", "armed_away")]) == "alarm"


def test_alarm_payload_normalizes_state_text():
    for raw, text in (
        ("disarmed", "已撤防"),
        ("armed_home", "在家布防"),
        ("armed_away", "离家布防"),
        ("arming", "布防中"),
        ("pending", "待验证"),
        ("triggered", "报警中"),
        ("weird_state", "weird_state"),   # 未知值原样，不猜
    ):
        payload = _payload([_State("alarm_control_panel.da_men", raw)])
        assert payload["value"] == text, raw
        assert payload["alarm_state"] == raw
        assert payload["readonly"] is True
        assert payload["triggered"] is (raw == "triggered")


def test_alarm_offline_says_offline_not_disarmed():
    payload = _payload([_State("alarm_control_panel.da_men", "unavailable")])
    assert payload["online"] is False
    assert payload["value"] == "离线"
    assert payload["triggered"] is False


def test_alarm_is_readonly_at_the_action_layer():
    """边界钉：动作白名单里绝不能出现 alarm —— 否则等于给公开令牌开布防面。"""
    assert "alarm_control_panel" not in ha_bridge._ACTIONS
    assert "alarm" not in ha_bridge._ACTIONS


# ── 3. 脚本进场景栏（可执行） ───────────────────────────────────

def _overview(monkeypatch, devices, entities, states):
    hass = SimpleNamespace(states=_States(states), data={})
    monkeypatch.setattr(api_mod, "_room_registry", lambda _h: _AreaReg({}))
    monkeypatch.setattr(api_mod.dr, "async_get", lambda _h: _DeviceReg(devices))
    monkeypatch.setattr(api_mod.er, "async_get", lambda _h: _EntityReg(entities))
    return api_mod._build_ha_overview(hass)


def test_script_appears_in_scene_bar(monkeypatch):
    devices = [_device("d-script", "离家模式")]
    entities = [_entity("script.li_jia", "d-script")]
    states = [
        _State("script.li_jia", "off", {"friendly_name": "离家模式"}),
        _State("scene.guan_ying", "2026-12-17T00:00:00", {"friendly_name": "观影"}),
        _State("input_button.da_kai", "2026-12-17T00:00:00", {"friendly_name": "打开"}),
    ]
    result = _overview(monkeypatch, devices, entities, states)
    kinds = {item["id"]: item["kind"] for item in result["scenes"]}
    assert kinds == {
        "scene.guan_ying": "scene",
        "script.li_jia": "script",
        "input_button.da_kai": "button",
    }


def test_script_exec_uses_whitelisted_turn_on():
    """脚本执行仍走 scene_exec → press → script.turn_on（不新开透传面）。"""
    assert ha_bridge._ACTIONS["script"]["press"] == "turn_on"
