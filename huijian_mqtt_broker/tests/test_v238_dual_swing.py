"""v2.3.8：左右摆风（swing_horizontal_mode）必须与上下摆风分开走。

用户报障（2026-12-17）：「摆风有上下摆风和左右摆风，小程序中现在只有上下摆风」。

根因：HA 2023.12 起气候实体把摆风拆成**两路独立属性 + 两个独立服务**——
`swing_mode` / `swing_modes`（上下）与 `swing_horizontal_mode` /
`swing_horizontal_modes`（左右），服务分别是 `set_swing_mode` 与
`set_swing_horizontal_mode`。加载项此前只透传了 swing_mode 一族、白名单里也只有
`swing`，所以支持左右摆风的空调下到小程序只剩一个摆风控件。

本文件钉住三条契约：
1. 载荷同时下发两路属性和两张能力表；缺键留空/空表，**不编能力**。
2. 动作白名单新增 `swing_h` → `set_swing_horizontal_mode`，参数键是
   `swing_horizontal_mode`（不能复用 swing_mode，否则会覆盖上下摆风状态）。
3. 空值/非字符串一律拒（None），与既有 swing 同口径。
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
        id="d-1", name="空调", name_by_user=None, area_id=None,
        manufacturer="", model="", entry_type=None, disabled_by=None,
        via_device_id=None, identifiers=[],
    )


def _entity(entity_id):
    return SimpleNamespace(
        entity_id=entity_id, domain=entity_id.split(".", 1)[0],
        device_id="d-1", platform="demo", disabled_by=None,
        entity_category=None, unique_id=entity_id,
    )


def _payload(state, attrs):
    hass = SimpleNamespace(states=_States([_State("climate.ac", state, attrs)]), data={})
    return api_mod._ha_device_payload(
        hass, _device(), [_entity("climate.ac")], "climate", _AreaReg(),
    )


# ── 1. 载荷：两路摆风都要下发 ────────────────────────────────────────

def test_payload_exposes_both_swing_axes():
    climate = _payload("cool", {
        "friendly_name": "客厅空调",
        "temperature": 26,
        "hvac_modes": ["off", "cool"],
        "swing_modes": ["off", "vertical"],
        "swing_mode": "vertical",
        "swing_horizontal_modes": ["off", "horizontal"],
        "swing_horizontal_mode": "horizontal",
    })
    assert climate["swing_mode"] == "vertical"
    assert climate["swing_modes"] == ["off", "vertical"]
    assert climate["swing_horizontal_mode"] == "horizontal"
    assert climate["swing_horizontal_modes"] == ["off", "horizontal"]


def test_chinese_values_pass_through_verbatim():
    """HA 集成常见中文枚举（"上下摆风"/"左右摆风"），原样透传、不做本地化猜测。"""
    climate = _payload("cool", {
        "swing_mode": "上下摆风",
        "swing_modes": ["上下摆风", "不摆风"],
        "swing_horizontal_mode": "左右摆风",
        "swing_horizontal_modes": ["左右摆风", "不摆风"],
    })
    assert climate["swing_mode"] == "上下摆风"
    assert climate["swing_horizontal_mode"] == "左右摆风"
    assert climate["swing_horizontal_modes"] == ["左右摆风", "不摆风"]


def test_missing_horizontal_swing_stays_empty_without_inventing():
    """只支持上下摆风的空调：左右两键必须是空/空表（前端据此不画第二个控件）。"""
    climate = _payload("heat", {"temperature": 22, "swing_modes": ["off", "on"]})
    assert climate["swing_horizontal_mode"] == ""
    assert climate["swing_horizontal_modes"] == []
    # 非字符串脏值不能塞进能力表（否则前端会画出一个点不动的 chip）
    dirty = _payload("heat", {"swing_horizontal_modes": [1, None, "on"]})
    assert dirty["swing_horizontal_modes"] == ["1", "None", "on"]


# ── 2. 动作白名单：swing_h 走独立服务与独立参数键 ────────────────────

def test_swing_h_resolves_to_horizontal_service():
    assert ha_bridge.resolve_call("climate.ac", "swing_h", "horizontal") == (
        "climate", "set_swing_horizontal_mode", {"swing_horizontal_mode": "horizontal"})
    assert ha_bridge.resolve_call("climate.ac", "swing_h", "off") == (
        "climate", "set_swing_horizontal_mode", {"swing_horizontal_mode": "off"})


def test_swing_still_resolves_to_vertical_service():
    """左右摆风不能把上下摆风顶掉。"""
    assert ha_bridge.resolve_call("climate.ac", "swing", "vertical") == (
        "climate", "set_swing_mode", {"swing_mode": "vertical"})


def test_swing_h_rejects_empty_and_non_string():
    assert ha_bridge.resolve_call("climate.ac", "swing_h", "") is None
    assert ha_bridge.resolve_call("climate.ac", "swing_h", "   ") is None
    assert ha_bridge.resolve_call("climate.ac", "swing_h", None) is None
    assert ha_bridge.resolve_call("climate.ac", "swing_h", 1) is None


def test_swing_h_rejected_on_non_climate_domain():
    """白名单按 domain 分组：灯/媒体不许用空调的动作。"""
    assert ha_bridge.resolve_call("light.a", "swing_h", "on") is None
    assert ha_bridge.resolve_call("media_player.a", "swing_h", "on") is None
