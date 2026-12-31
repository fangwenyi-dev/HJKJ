# -*- coding: utf-8 -*-
"""v3.0.4：网关手机页筛选行右侧的 HA 语音助手入口。

复用语音加载项的 native-assist.js：优先 Companion App 外部总线 assist/show，
其次 HA 同源前端 `_showVoiceCommandDialog`，再退回 ?conversation=1。
按钮默认 hidden，仅脚本判定环境可用后显示；桌面端由 CSS 隐藏。
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WWW = ROOT / "www"


def _read(*parts: str) -> str:
    return WWW.joinpath(*parts).read_text(encoding="utf-8")


def test_gateway_mobile_filter_has_ha_assist_entry():
    index = _read("index.html")
    for marker in (
        'class="room-voice-btn" id="gwVoiceAssistBtn"',
        "data-native-assist",
        'href="homeassistant://navigate/?conversation=1"',
        'target="_top"',
        "hidden",
        'aria-label="打开 HA 语音助手"',
    ):
        assert marker in index, marker
    assert index.index('id="roomFilter"') < index.index('id="gwVoiceAssistBtn"')
    assert 'src="js/native-assist.js?v=3.0.5"' in index
    assert index.index('js/native-assist.js') < index.index('js/huijian.js')


def test_gateway_voice_entry_is_mobile_only_and_reveal_aware():
    css = _read("css", "starsea-views.css")
    assert ".room-voice-btn { display: none; }" in css
    assert "html[data-theme] #homePanel .room-tools .room-voice-btn" in css
    assert "width: 40px;" in css and "height: 40px;" in css
    assert ".room-voice-btn[hidden] { display: none !important; }" in css
    assert "@media (max-width: 640px)" in css


def test_gateway_voice_bridge_keeps_native_assist_paths():
    js = _read("js", "native-assist.js")
    for marker in (
        'type: "assist/show"',
        'pipeline_id: "preferred"',
        "start_listening: true",
        "externalAppV2",
        "externalApp",
        "externalBus",
        "_showVoiceCommandDialog",
        "addEventListener(\"click\"",
        "event.preventDefault()",
    ):
        assert marker in js, marker
    # 与语音加载项同源，避免两套桥接实现漂移。
    donor = ROOT.parent / "huijian_voice" / "www" / "js" / "native-assist.js"
    if donor.exists():
        assert (WWW / "js" / "native-assist.js").read_bytes() == donor.read_bytes()
