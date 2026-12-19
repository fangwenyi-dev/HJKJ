"""v2.3.6 Web 详情面板与小程序 HA 详情补齐的契约钉。

用户 4 条反馈（2026-12-16）：
  1) 小程序空调设计不如 HA 面板，照 HA 的改；
  2) 空调温度要能直接输入数字；
  3) 小程序灯光详情内容太少；
  4) 音乐播放器详情只有播放/暂停，没有下一首等——按 HA 实体能力补齐。

本文件钉 Web 侧（插件面板）对应的改动；小程序侧见其仓 home-bridge.test.js
的 haDetailV2Pins；动作白名单见 test_v240_home_bridge.py。
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
JS = (ROOT / "www" / "js" / "huijian.js").read_text(encoding="utf-8")
CSS = (ROOT / "www" / "css" / "ha-devices.css").read_text(encoding="utf-8")


def test_climate_temp_is_editable_input():
    # 目标温度从只读数字改成 number input（回车/失焦提交）
    assert 'data-ha-temp="1"' in JS
    assert 'class="ha-temp-value ha-temp-input"' in JS
    assert 'type="number"' in JS
    # change 事件里必须真的处理它，否则输入框只是摆设
    assert "target.matches('input[data-ha-temp]')" in JS
    assert "haCallService('climate', 'set_temperature'" in JS
    assert "data-ha-step" in JS


def test_temp_input_clamps_and_snaps_to_step():
    start = JS.index("target.matches('input[data-ha-temp]')")
    block = JS[start:start + 1400]
    assert "Math.max(tLo, Math.min(tHi, tRaw))" in block, "输入值没夹在 min/max"
    assert "tStep" in block and "data-ha-step" in block, "没按 target_temp_step 归一步长"
    assert "data-ha-target" in block, "提交后没同步面板的 data-ha-target（下次 +/- 基准会错）"


def test_detail_media_has_transport_controls():
    assert "function _haDetailMedia(d)" in JS
    for token in (
        "data-ha-media-prev",
        "data-ha-media-next",
        "data-ha-media-mute",
        "data-ha-media-source",
        "data-ha-volume",
        "data-ha-shuffle",
        "data-ha-repeat",
        "ha-detail-media-head",
    ):
        assert token in JS, "媒体详情缺控制点: " + token
    # 能力位驱动：不支持的能力不假造按钮
    assert "d.can_prev !== false" in JS
    assert "d.can_volume" in JS
    assert "d.can_source" in JS
    assert "d.can_shuffle" in JS
    assert "d.can_repeat" in JS


def test_media_detail_replaces_bare_branch():
    # 详情面板的 media_player 分支必须走 _haDetailMedia（而不是旧的只显示 track/artist）
    start = JS.index("function renderHaDetail()")
    block = JS[start:start + 2500]
    assert "html = _haDetailMedia(d);" in block
    assert "'正在播放'" not in block, "旧的内联 track/artist 分支还在（会被新分支覆盖漏掉）"


def test_media_hero_button_is_play_pause_not_power():
    func = JS[JS.index("function _haDetailHead("):]
    func = func[:func.index("function _haDetailLight(")]
    assert "d.domain === 'media_player'" in func
    assert 'data-ha-media="1"' in func, "媒体详情的 hero 按钮应是播放/暂停"
    # 电源分支对媒体实体不再误发 light.turn_on
    handler = JS[JS.index("if (target.hasAttribute('data-ha-power'))"):]
    handler = handler[:handler.index("if (target.hasAttribute('data-ha-media'))")]
    assert "type === 'media_player' ? 'media_player'" in handler
    assert "media_play_pause" in handler


def test_shuffle_and_repeat_handlers_exist():
    for token in (
        "data-ha-shuffle",
        "data-ha-repeat",
        "shuffle_set",
        "repeat_set",
        "_haRepeatLabel",
        "data-ha-shuffle=",
        "data-ha-repeat=",
        "data-ha-shuffle-on",
        "data-ha-repeat-mode",
    ):
        assert token in JS, "缺随机/循环的渲染或处理器: " + token


def test_detail_panel_attrs_carry_media_state():
    start = JS.index("function renderHaDetail()")
    block = JS[start:start + 1500]
    # v2.5.2（W7）：状态位与按钮控件标记分名——面板上挂的是 *-on / *-mode。
    for attr in ("data-ha-muted", "data-ha-shuffle-on", "data-ha-repeat-mode", "data-ha-step"):
        assert attr in block, "详情面板根节点缺状态位: " + attr


def test_css_has_new_input_and_media_detail_rules():
    for token in (".ha-temp-input", ".ha-temp-value-wrap", ".ha-detail-media-head",
                  ".ha-detail-ctrl", ".ha-detail-extras", ".media-btn-txt"):
        assert token in CSS, "缺样式: " + token
