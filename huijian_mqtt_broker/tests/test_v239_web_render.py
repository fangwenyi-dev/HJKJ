"""v2.3.9：Web 面板必须真的渲染新接入的七类设备。

根因（2026-12-17 复核 v2.3.8）：载荷已经吐出 cover/switch/lock/fan/input_boolean/
button/binary_sensor/other，但 `haDeviceCard` 只认 light/climate/media_player/
sensor/keypad/voice，其余分支的 `body` 恒为空；而 `renderHaDevices` 是**全量渲染**，
于是这些设备在网页上变成"只有名字、没有状态"的空白卡——发版说明却写着
「Web 面板与小程序因此都没有这些卡」，属于承诺了没落地。

这些断言按锚点文本钉住 JS/CSS；它们不跑浏览器，只防"以后又忘了一个分支"。
"""
import pathlib

WWW = pathlib.Path(__file__).resolve().parents[1] / "www"
JS = (WWW / "js" / "huijian.js").read_text(encoding="utf-8")
CSS = (WWW / "css" / "ha-devices.css").read_text(encoding="utf-8")


def _card_body() -> str:
    """切出 haDeviceCard 函数体：别把别处的同名判断当成卡片渲染。"""
    start = JS.index("function haDeviceCard(d) {")
    end = JS.index("function haSceneCard(s) {", start)
    return JS[start:end]


def test_card_body_covers_every_new_domain():
    body = _card_body()
    for domain in (
        "cover", "switch", "fan", "lock", "button",
        "binary_sensor", "input_boolean", "other",
    ):
        assert "domain === '%s'" % domain in body, (
            "haDeviceCard 缺 %s 分支——这类设备在网页上会是空白卡" % domain)


def test_card_action_uses_generic_command_hook():
    """新类型不能借用 data-ha-power（处理器对未知域默认发 light.turn_on，必失败）。"""
    body = _card_body()
    assert "data-ha-cmd" in body, "新类型的动作按钮必须走 data-ha-cmd"
    assert "homeassistant" in JS, "开关类应走 homeassistant.toggle"


def test_command_handler_maps_services_from_a_fixed_table():
    at = JS.index("if (target.hasAttribute('data-ha-cmd'))")
    chunk = JS[at:at + 1800]
    for service in ("open_cover", "close_cover", "stop_cover", "lock", "unlock", "press"):
        assert service in chunk, "动作表缺 %s" % service
    assert "cmdTable[" in chunk, "服务名必须从固定表里取，不能透传"


def test_readings_are_rendered():
    assert "function haReadingsHtml(" in JS
    assert "d.readings" in JS
    assert ".ha-readings" in CSS
    assert ".ha-reading" in CSS


def test_detail_power_button_only_for_light_and_climate():
    """复核发现：详情页给所有域都画了电源键，点锁/窗帘会发 light.turn_on。"""
    at = JS.index("function _haDetailHead(")
    chunk = JS[at:at + 1600]
    assert "d.domain === 'light' || d.domain === 'climate'" in chunk
    assert "heroBtn = ''" in chunk, "其它域必须没有 hero 电源键"


def test_detail_generic_panel_covers_new_domains():
    assert "function _haDetailGeneric(" in JS
    dispatch = JS[JS.index("function renderHaDetail() {"):]
    dispatch = dispatch[:dispatch.index("html += '<div class=\"sheet-sec\">'")]
    for domain in ("cover", "switch", "fan", "lock", "button", "binary_sensor", "other"):
        assert "domain === '%s'" % domain in dispatch, "详情页没接 %s" % domain


def test_other_domain_has_styling():
    assert ".bento-other" in CSS, "只读兜底卡没有配色，会退回默认样式"
