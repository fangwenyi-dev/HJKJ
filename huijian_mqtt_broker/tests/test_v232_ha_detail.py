"""v2.3.2：HA 设备详情面板（射灯/空调点开后的一层）。

两段契约：
1. 后端把「详情才需要」的能力字段（色温区间、效果列表、摆风、预设、步进）
   归一化下发；缺字段就留空，绝不编默认值让面板画出假控件。
2. 前端面板是 body 级单例（卡片会被轮询整片重绘），卡片可点开、
   面板内控件能按作用域取到实体，且卡片上的电源键不会被详情拦截。
"""
from pathlib import Path
from types import SimpleNamespace

from custom_components.window_controller_gateway import api as api_mod

ROOT = Path(__file__).resolve().parents[1]
JS = (ROOT / "www" / "js" / "huijian.js").read_text(encoding="utf-8")
CSS = (ROOT / "www" / "css" / "ha-devices.css").read_text(encoding="utf-8")


class _AreaReg:
    def __init__(self, areas):
        self.areas = dict(areas)

    def async_get_area(self, area_id):
        return self.areas.get(area_id)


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


def _device(device_id, name, *, area_id=None, manufacturer="", model=""):
    return SimpleNamespace(
        id=device_id, name=name, name_by_user=None, area_id=area_id,
        manufacturer=manufacturer, model=model, entry_type=None,
        disabled_by=None, via_device_id=None, identifiers=[],
    )


def _entity(entity_id, device_id, platform):
    return SimpleNamespace(
        entity_id=entity_id, domain=entity_id.split(".", 1)[0],
        device_id=device_id, platform=platform, disabled_by=None,
        entity_category=None, unique_id=entity_id,
    )


AREA_REG = _AreaReg({"area_office": SimpleNamespace(name="办公室")})


def _payload(entity_id, state, attrs, kind, platform="zha"):
    hass = SimpleNamespace(
        states=_States([_State(entity_id, state, attrs)]), data={})
    return api_mod._ha_device_payload(
        hass, _device("d-1", "设备", area_id="area_office"),
        [_entity(entity_id, "d-1", platform)], kind, AREA_REG,
    )


# ── 后端：色温区间换算 ───────────────────────────────────────


def test_kelvin_range_reads_new_kelvin_attributes():
    current, low, high = api_mod._ha_kelvin_range({
        "color_temp_kelvin": 4000,
        "min_color_temp_kelvin": 2700,
        "max_color_temp_kelvin": 6500,
    })
    assert (current, low, high) == (4000, 2700, 6500)


def test_kelvin_range_falls_back_to_mireds():
    """旧集成只报 mireds：K = 1e6/mired，且 min_mireds 对应最冷（最高 K）。"""
    current, low, high = api_mod._ha_kelvin_range({
        "color_temp": 250,      # 4000K
        "min_mireds": 154,      # 6493.5K  ← 最冷，四舍五入 6494
        "max_mireds": 500,      # 2000K    ← 最暖
    })
    assert current == 4000
    assert low == 2000 and high == 6494


def test_kelvin_range_returns_none_when_absent():
    assert api_mod._ha_kelvin_range({}) == (None, None, None)
    # 非法值（0 / 字符串 / NaN）不能算出假区间。
    assert api_mod._ha_kelvin_range({
        "color_temp_kelvin": "4000", "min_color_temp_kelvin": 0,
        "max_color_temp_kelvin": float("nan"),
    }) == (None, None, None)


def test_light_payload_exposes_color_temp_and_effects():
    light = _payload("light.spot", "on", {
        "friendly_name": "射灯",
        "supported_color_modes": ["color_temp", "brightness"],
        "brightness": 153,
        "color_temp_kelvin": 3200,
        "min_color_temp_kelvin": 2200,
        "max_color_temp_kelvin": 6500,
        "effect": "呼吸",
        "effect_list": ["无效果", "呼吸"],
    }, "light")
    assert light["supports_brightness"] is True
    assert light["supports_color_temp"] is True
    assert (light["kelvin"], light["min_kelvin"], light["max_kelvin"]) == (3200, 2200, 6500)
    assert light["effect"] == "呼吸"
    assert light["effects"] == ["无效果", "呼吸"]


def test_onoff_light_reports_no_color_temp_even_with_kelvin_attr():
    """纯开关灯即便碰巧带 color_temp_kelvin，也不能画出色温滑杆。"""
    light = _payload("light.plain", "on", {
        "friendly_name": "开关灯",
        "supported_color_modes": ["onoff"],
        "supported_features": 0,
        "color_temp_kelvin": 4000,
    }, "light")
    assert light["supports_brightness"] is False
    assert light["supports_color_temp"] is False
    assert light["kelvin"] is None and light["min_kelvin"] is None


def test_light_payload_without_effect_list_is_empty():
    light = _payload("light.simple", "off", {
        "friendly_name": "简单灯",
        "supported_color_modes": ["brightness"],
    }, "light")
    assert light["effects"] == []
    assert light["effect"] == ""


def test_climate_payload_exposes_swing_preset_and_step():
    climate = _payload("climate.ac", "cool", {
        "friendly_name": "办公室空调",
        "temperature": 26.5,
        "current_temperature": 25.1,
        "hvac_modes": ["off", "cool", "heat"],
        "fan_modes": ["auto", "level1"],
        "fan_mode": "level1",
        "swing_modes": ["off", "on"],
        "swing_mode": "on",
        "preset_modes": ["none", "eco"],
        "preset_mode": "eco",
        "target_temp_step": 1,
        "min_temp": 16,
        "max_temp": 30,
    }, "climate")
    assert climate["swing_mode"] == "on"
    assert climate["swing_modes"] == ["off", "on"]
    assert climate["preset_mode"] == "eco"
    assert climate["preset_modes"] == ["none", "eco"]
    assert climate["target_step"] == 1


def test_climate_payload_defaults_step_without_inventing_swing():
    climate = _payload("climate.bare", "heat", {
        "friendly_name": "裸空调",
        "temperature": 22,
    }, "climate")
    assert climate["target_step"] == 0.5
    assert climate["swing_modes"] == [] and climate["preset_modes"] == []
    assert climate["swing_mode"] == "" and climate["preset_mode"] == ""


# ── 前端：面板结构与作用域 ───────────────────────────────────


def test_detail_sheet_is_body_level_singleton():
    """面板必须挂在 body 上：卡片在滚动容器里且 hover 有 transform，
    塞进卡片会被裁切/锁死定位（开窗器抽屉同款教训）。"""
    assert "document.getElementById('haDetailRoot')" in JS
    assert "document.body.appendChild(root)" in JS
    assert "'<div class=\"sheet-panel\" id=\"haDetailPanel\"" in JS
    assert "function openHaDetail(" in JS and "function closeHaDetail(" in JS
    assert "document.body.classList.add('sheet-locked')" in JS


def test_detail_scope_resolves_card_or_panel():
    assert "function haActionScope(" in JS
    assert "node.closest('.ha-device')" in JS
    assert "node.closest('#haDetailPanel')" in JS
    # 动作处理器改用作用域解析，不再只认 .ha-device。
    handler = JS[JS.index("function haHandleAction("):]
    handler = handler[:handler.index("function haHandleChange(")]
    assert "haActionScope(target)" in handler


def test_card_click_opens_detail_but_controls_do_not():
    binder = JS[JS.index("function bindHaControls("):]
    binder = binder[:binder.index("// ========== v2.3.2") if "// ========== v2.3.2" in binder else 4000]
    assert "openHaDetail(card.getAttribute('data-ha-entity') || '')" in JS
    # 控件白名单：点电源/模式/滑杆/下拉不弹面板。
    assert "'[data-ha-power],[data-ha-mode],[data-ha-temp-step],[data-ha-media],input,select,button,a,label'" in JS
    # 键盘可达：Enter/空格等价点击。
    assert "event.key !== 'Enter' && event.key !== ' '" in JS


def test_cards_are_keyboard_focusable():
    assert "' tabindex=\"0\"'" in JS or "tabindex=\\\"0\\\"" in JS


def test_detail_controls_cover_light_and_climate_surfaces():
    # v2.4.3：摆风从"一个 select"改为"上下 / 左右两组分段按钮"（用户点报只有开关没有
    # 左右）。契约随之更新：data-ha-swing 仍是上下那一组，新增 data-ha-swing-h 管左右，
    # 且左右必须走独立的 set_swing_horizontal_mode（HA 侧是两套属性两个服务）。
    for token in (
        "data-ha-kelvin=\"1\"",
        "data-ha-effect=\"1\"",
        "haSwingChips('swing'",
        "haSwingChips('swing-h'",
        "data-ha-preset-mode=",
        "color_temp_kelvin: kelvin",
        "set_swing_mode",
        "set_swing_horizontal_mode",
        "set_preset_mode",
    ):
        assert token in JS, "详情面板缺能力入口: " + token
    # 亮度/风速仍走老服务，不能因为新面板改掉既有下发口径。
    assert "brightness_pct: level" in JS
    assert "set_fan_mode" in JS


def test_detail_panel_refreshes_from_polling():
    """轮询整片重绘卡片后，开着面板要把新数据灌回去；拖动中跳过该轮。"""
    assert "function refreshHaDetail(" in JS
    body = JS[JS.index("function renderHaDevices("):]
    body = body[:body.index("async function _loadHaDevicesNow")]
    assert "refreshHaDetail()" in body
    refresh = JS[JS.index("function refreshHaDetail("):]
    refresh = refresh[:refresh.index("function _haInfoRow(")]
    assert "tag === 'INPUT' || tag === 'SELECT'" in refresh
    assert "closeHaDetail()" in refresh


def test_detail_panel_styles_exist():
    for token in (
        ".ha-detail-hero",
        ".ha-detail-power",
        ".ha-detail-value",
        ".ha-temp-value",
        ".ha-detail-modes",
        ".ha-chip-row",
        ".ha-info-row",
    ):
        assert token in CSS, "详情面板样式缺失: " + token
    # 面板不在 .bento-* 卡里，必须自带强调色变量，否则 chip/power 拿到空值。
    assert '#haDetailPanel[data-ha-type="light"]' in CSS
    assert "--accent-rgb: 217, 179, 108" in CSS
    # 卡片可点：光标与键盘焦点都要有可见反馈。
    assert ".ha-device { cursor: pointer; }" in CSS
    assert ".ha-device:focus-visible" in CSS
