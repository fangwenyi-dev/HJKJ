# -*- coding: utf-8 -*-
"""v1.7.10 基础 / v1.7.11 起：手机语音入口与语音加载项 Web UI 回归。

钉三件事：
1. 管理页保留 HA 原生 Assist 指南，同时提供 HTTP 可用的网页语音入口
   （浏览器不开放麦克风时改走系统录音机，不再传播“原生在 HTTP 一定能录”的假前提）；
2. 大模型四个全局开关改即改即存，并在引擎页保留常驻保存条，修复旧保存
   按钮被移到「设备与设置」导致用户勾选后误以为已保存的根因；
3. 手机端五入口变成固定底部导航，保存条固定在导航上方，内容不被遮挡。
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WWW = ROOT / "www"


def _read(*parts: str) -> str:
    return (WWW.joinpath(*parts)).read_text(encoding="utf-8")


def _section(html: str, section_id: str) -> str:
    start = html.index(f'<section id="{section_id}"')
    end = html.index("</section>", start)
    return html[start:end]


def _nav(html: str) -> str:
    start = html.index('<nav class="top-tabs v2-top-tabs"')
    end = html.index("</nav>", start)
    return html[start:end]


def test_head_drops_deleted_pwa_manifest_and_apple_icon_references():
    html = _read("index.html")
    head = html[:html.index("</head>")]
    for stale in ('rel="manifest"', "apple-touch-icon", "mobile-web-app-capable"):
        assert stale not in head, f"v1.7.10 不再推广浏览器 PWA，head 仍有坏引用：{stale}"
    assert '<link rel="icon" type="image/png" href="img/logo.png">' in head
    assert not (WWW / "manifest.json").exists()


def test_five_app_tabs_use_icons_and_voice_is_first_class():
    html = _read("index.html")
    nav = _nav(html)
    assert nav.count('role="tab"') == 5
    assert 'role="tablist"' in nav
    assert 'href="./"' not in nav, "语音控制首页链接已废除，手机语音改走原生 Assist"
    assert re.findall(r'data-v2-tab="([^"]+)"', nav) == [
        "overview", "voice", "engine", "scenes", "devices",
    ]
    for icon in ("v2i-home", "v2i-mic", "v2i-chip", "v2i-bolt", "v2i-sliders"):
        assert f'id="{icon}"' in html
        assert f'href="#{icon}"' in nav
    assert nav.count('class="tab-label-full"') == 5
    assert nav.count('class="tab-label-short"') == 5
    assert '<section id="tab-voice"' in html


def test_voice_page_guides_native_assist_and_the_three_entities():
    html = _read("index.html")
    voice = _section(html, "tab-voice")
    for marker in (
        "Home Assistant Companion App", "原生 Assist", "慧尖语音",
        "stt.huijian_asr", "conversation.huijian_agent", "tts.huijian_speech",
    ):
        assert marker in voice
    assert "一加 12" in voice and "Assist 小组件" in voice
    assert "长按桌面空白" in voice and "开始聆听" in voice
    assert "Assist for Android" in voice and "设为默认" in voice
    assert "iPhone / iPad" in voice and "快捷指令" in voice
    # 网页语音是 HTTP 下可用入口；原生 Assist 只作备选并明示限制。
    assert 'href="assistant.html"' in voice
    assert "HTTP 可用" in voice and "手机系统录音机" in voice
    assert "能否在 HTTP 下录音取决于手机系统和 HA 连接方式" in voice
    assert "不需要 HTTPS" not in voice
    assert "getUserMedia" not in voice and "holdMic" not in voice


def test_overview_has_phone_voice_entry_and_voice_page_links_to_engine():
    html = _read("index.html")
    overview = _section(html, "tab-status")
    voice = _section(html, "tab-voice")
    assert 'data-v2-goto="voice"' in overview
    assert 'href="assistant.html"' in overview
    assert "手机浏览器里直接控制" in overview
    assert 'data-v2-goto="engine"' in voice

    js = _read("js", "v2.js")
    assert 'voice: ["tab-voice"]' in js
    assert "voice: \"voice\"" in js and "mobile: \"voice\"" in js
    assert 'document.body.setAttribute("data-v2-top-tab", name);' in js
    assert 'closest("[data-v2-goto]")' in js
    assert 'setTopTab(name);' in js


def test_llm_toggles_autosave_immediately_and_roll_back_on_failure():
    html = _read("index.html")
    js = _read("js", "v2.js")
    for field, key, label in (
        ("llm_enabled", "enabled", "大模型兜底"),
        ("llm_stream", "stream", "流式回答"),
        ("llm_scene_write", "allow_scene_write", "大模型写语音场景权限"),
        ("llm_auto_write", "allow_automation_write", "大模型写自动化权限"),
    ):
        m = re.search(rf'<input id="{field}"[^>]*>', html)
        assert m and 'data-v2-autosave="llm"' in m.group(0), field
        assert f'["{field}", "{key}", "{label}"]' in js
    assert "patch.llm[key] = desired" in js
    assert 'postJson("/api/settings", patch)' in js
    # 静态 data-v2-autosave 只作说明标记；绑定去重必须用另一个标记，
    # 否则 initLlmAutoSave 看到 HTML 里已有属性就直接 return，监听器永不挂上。
    assert 'if (!input || input.dataset.v2AutosaveBound === "1") return;' in js
    assert 'input.dataset.v2AutosaveBound = "1";' in js
    assert "initLlmAutoSave();" in js
    assert "input.checked = !desired" in js, "自动保存失败必须回滚勾选"
    assert '已自动保存：' in js and '已恢复原状态' in js
    assert "settings.insertBefore(legacyCard" in js, "大模型总开关应先于 STT/TTS/NLU 展示"

    llm_card = html[html.index('id="llm_enabled"'):]
    llm_card = llm_card[:llm_card.index("</section>")]
    assert "立即生效并自动保存" in llm_card
    lead = html[html.index('<section id="tab-settings"'):]
    lead = lead[:lead.index("</div>")]
    assert "改动即" in lead and "自动保存" in lead
    assert "常驻的「保存设置」" in lead


def test_engine_save_bar_is_fixed_and_always_visible_on_engine_tab():
    css = _read("css", "v2.css")
    js = _read("js", "v2.js")
    assert 'body[data-v2-top-tab="engine"] .v2-engine-save { display: flex; }' in css
    head = css[css.index(".v2-engine-save {"):css.index("}", css.index(".v2-engine-save {"))]
    assert "position: fixed;" in head and "display: none;" in head
    assert "z-index: 60;" in head
    assert "body[data-v2-top-tab=\"engine\"] .page { padding-bottom: 96px; }" in css
    assert 'id="v2EngineSave"' in js


def test_mobile_navigation_is_fixed_bottom_five_column_with_safe_area():
    css = _read("css", "v2.css")
    media = css[css.index("@media (max-width: 760px)"):]
    block = media[:media.index(".top-tab {", media.index(".v2-top-tabs {"))]
    assert "position: fixed;" in block
    assert "grid-template-columns: repeat(5, minmax(0, 1fr));" in block
    assert "env(safe-area-inset-bottom, 0px)" in block
    assert "overflow: visible;" in block
    assert ".top-tab {" in media
    tab = media[media.index(".top-tab {"):media.index("}", media.index(".top-tab {"))]
    assert "min-height: 50px;" in tab
    assert "flex-direction: column;" in tab
    assert ".tab-label-full { display: none; }" in media
    assert ".tab-label-short { display: inline; }" in media
    # 旧 640px 规则会封死卡片宽度；本版必须恢复满宽与内边距。
    assert ".card { max-width: none; width: auto; margin: 0 0 12px; padding: 16px;" in media
    # 引擎页 toast 避开保存条；普通页 toast 避开底部导航。
    assert 'body[data-v2-top-tab="engine"] #toast {' in media
    assert "bottom: calc(144px + env(safe-area-inset-bottom, 0px));" in media
    assert "#toast { bottom: calc(78px + env(safe-area-inset-bottom, 0px));" in media
    assert "input:not([type]), select, textarea { font-size: 16px; min-height: 44px; }" in media


def test_readme_describes_web_and_native_voice_paths():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "网页语音" in readme and "系统录音机" in readme
    assert "HTTP" in readme
    assert "HA Companion App" in readme or "Home Assistant Companion App" in readme
    assert "Assist" in readme and "慧尖语音" in readme
    assert "手机浏览器打开加载项" not in readme, "旧浏览器直取麦克风的不实承诺不得回潮"
    assert "HTTPS 前提" not in readme
    assert "PWA" not in readme
