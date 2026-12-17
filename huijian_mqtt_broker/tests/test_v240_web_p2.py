"""v2.4.0：Web 面板跟随 P2/P3（安防只读 + 脚本卡片 + 窗帘/风速滑杆）。

跑浏览器不是这套测试的目标，它只钉"以后又忘了一个分支"这种情况：
- 安防卡此前没有渲染分支（Web 会退回空白卡），必须与小程序同口径只读；
- 脚本此前在场景栏里被当成"快捷按钮"，文案会误导（点下去是运行脚本）；
- 窗帘开合度 / 风扇风速此前 Web 详情只有按钮，调不到中间值（小程序有滑杆）。
"""
import pathlib

WWW = pathlib.Path(__file__).resolve().parents[1] / "www"
JS = (WWW / "js" / "huijian.js").read_text(encoding="utf-8")
CSS = (WWW / "css" / "ha-devices.css").read_text(encoding="utf-8")


def _card_body() -> str:
    start = JS.index("function haDeviceCard(d) {")
    end = JS.index("function haSceneCard(s) {", start)
    return JS[start:end]


def test_alarm_is_rendered_readonly():
    body = _card_body()
    assert "domain === 'alarm'" in body, "haDeviceCard 缺 alarm 分支（会退回空白卡）"
    assert "alarm" in JS, "缺 alarm 图标"
    assert "触发" not in body.split("domain === 'alarm'")[1][:200], (
        "安防不该画「触发」这类可操作文案")
    assert ".bento-alarm" in CSS, "安防卡没有配色"


def test_alarm_detail_is_readonly_and_explains_why():
    at = JS.index("function _haDetailGeneric(")
    chunk = JS[at:at + 7000]
    assert "domain === 'alarm'" in chunk, "详情页没接安防"
    assert "布防状态" in chunk, "详情页没说清这是布防状态"
    dispatch = JS[JS.index("function renderHaDetail() {"):]
    dispatch = dispatch[:dispatch.index("html += '<div class=\"sheet-sec\">'")]
    assert "domain === 'alarm'" in dispatch, "详情分发漏了安防"


def test_script_scene_card_has_its_own_label():
    at = JS.index("function haSceneCard(s) {")
    chunk = JS[at:at + 700]
    assert "运行脚本" in chunk, "脚本卡片仍被写成快捷按钮"


def test_cover_position_slider_exists_and_commits():
    assert "data-ha-cover-pos" in JS, "详情页缺窗帘开合度滑杆"
    change_at = JS.index("function haHandleChange(")
    change = JS[change_at:change_at + 2600]
    assert "data-ha-cover-pos" in change, "滑杆松手没接服务调用"
    assert "set_cover_position" in change


def test_fan_percentage_slider_exists_and_commits():
    assert "data-ha-fan-pct" in JS, "详情页缺风扇风速滑杆"
    change_at = JS.index("function haHandleChange(")
    change = JS[change_at:change_at + 3200]
    assert "data-ha-fan-pct" in change, "风速滑杆松手没接服务调用"
    assert "set_percentage" in change


def test_slider_live_label_updates_while_dragging():
    """拖动过程只回显数字（不发服务），与灯亮度同一套纪律。"""
    at = JS.index("function haHandleInput(")
    chunk = JS[at:at + 1600]
    assert "cover-pos-value" in chunk and "fan-pct-value" in chunk, "拖动公式没回显数字"


def test_script_executes_through_scene_card():
    """脚本与小程序的执行口径一致：都走 scene_exec（不新开透传面）。"""
    at = JS.index("function haSceneCard(s) {")
    chunk = JS[at:at + 900]
    assert "data-ha-scene-id" in chunk
