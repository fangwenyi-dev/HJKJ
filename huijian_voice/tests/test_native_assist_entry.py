# -*- coding: utf-8 -*-
"""语音 Web 一键打开官方 App 原生 Assist 的入口与桥接守卫。

管理页和网页语音页只使用官方公开的能力：
- Companion App 的 external bus `assist/show`（App 内直接打开原生 AssistActivity）；
- `homeassistant://navigate` 深链（浏览器唤起官方 App）。

网页不能修改系统默认助手，入口也不得在用户点击前自动打开麦克风。
"""
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
WWW = ROOT / "www"


def _read(*parts: str) -> str:
    return (WWW.joinpath(*parts)).read_text(encoding="utf-8")


def test_native_assist_script_uses_official_external_bus_and_deep_link():
    js = _read("js", "native-assist.js")
    assert 'type: "assist/show"' in js
    assert 'pipeline_id: "preferred"' in js
    assert "start_listening: true" in js
    assert "externalAppV2" in js and "externalApp" in js
    assert "externalBus" in js and "postMessage" in js
    assert 'type: "externalBus"' in js and "ASSIST_V2_MESSAGE" in js
    assert "webkit.messageHandlers" in js and 'kind: "ios"' in js
    assert "window.top" in js and 'kind === "v2"' in js
    assert "/Android/i.test(ua)" in js
    assert "addEventListener(\"click\"" in js
    assert "event.preventDefault()" in js
    # v1.7.14：同一入口优先调用同源 HA 前端自己的语音助手对话框。
    assert "_showVoiceCommandDialog" in js
    assert "findHaHost" in js
    assert "ha-voice-command-dialog" in js and "ha-assist-chat" in js
    assert "_startListening" in js


def test_management_and_web_voice_pages_load_native_assist_entry():
    index = _read("index.html")
    assistant = _read("assistant.html")

    for html in (index, assistant):
        assert "js/native-assist.js" in html
        assert 'data-native-assist' in html
        assert 'href="homeassistant://navigate/?conversation=1"' in html
        assert 'target="_top"' in html
        assert 'id="nativeAssist' in html
        assert " hidden" in html

    assert 'data-native-assist-note' in index
    assert index.index("js/native-assist.js") < index.index("js/v2.js")
    assert assistant.index("js/native-assist.js") < assistant.index("js/assistant.js")
    assert 'id="nativeAssistHeaderLink"' in index
    assert 'id="nativeAssistTabLink"' in index
    assert 'id="nativeAssistLink"' in assistant

    css = _read("css", "v2.css")
    assert "[data-native-assist][hidden]," in css
    assert ".v2-header-actions {" in css
    assert ".v2-native-actions {" in css
    assert ".v2-native-assist-link {" in css

    assist_css = _read("css", "assistant.css")
    assert ".native-assist-btn {" in assist_css
    assert ".native-assist-short { display: none; }" in assist_css
    assert "@media (max-width: 420px)" in assist_css


def test_native_assist_entry_stays_inside_lora_header_and_voice_actions():
    index = _read("index.html")
    header = index[index.index('<header class="header">'):index.index("</header>")]
    assert 'class="v2-header-actions"' in header
    assert 'id="nativeAssistHeaderLink"' in header
    assert 'id="webVoiceHeaderLink"' in header

    voice = index[index.index('<section id="tab-voice"'):]
    assert 'id="nativeAssistTabLink"' in voice
    assert 'id="webVoiceTabLink"' in voice
    assert "不会修改你在 HA 中已有的 Assist 管道" in voice
    assert "查看原生设置" not in voice
