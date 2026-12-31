# -*- coding: utf-8 -*-
"""v1.7.10 基础 / v1.7.11 起：手机语音入口与语音加载项 Web UI 回归。

钉三件事：
1. 管理页/网页语音页直接打开 HA 自带的语音助手（不再展示原生设置指南），
   同时保留网页语音入口（HTTPS 下按住说话、松手自动识别并发送；HTTP 下只引导
   HA 自带/原生 Assist 或键盘，不做录音文件回退）；
2. 大模型四个全局开关改即改即存，并在引擎页保留常驻保存条，修复旧保存
   按钮被移到「设备与设置」导致用户勾选后误以为已保存的根因；
3. 手机端入口保持顶部横向滚动；保存条固定在底部，内容不被遮挡。
   （2026-12-31：新增「音乐」页签 → 七个入口）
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


def test_lora_text_tabs_and_voice_is_first_class():
    html = _read("index.html")
    nav = _nav(html)
    assert nav.count('role="tab"') == 7
    assert 'role="tablist"' in nav
    assert 'href="./"' not in nav, "管理页只保留这些内部入口"
    assert re.findall(r'data-v2-tab="([^"]+)"', nav) == [
        "overview", "voice", "models", "backend", "scenes", "music", "devices",
    ]
    # LoRa 同款：纯文字页签，不在页签里塞图标/短标签第二套字。
    assert 'class="nav-ico"' not in nav
    assert 'tab-label-short' not in nav
    assert re.findall(r'>([^<>]+)</button>', nav) == [
        "概览", "手机语音", "语音模型", "大模型后端", "场景与自动化", "音乐", "设备与设置",
    ]
    assert '<section id="tab-voice"' in html


def test_voice_page_opens_ha_assist_directly_and_keeps_web_voice():
    html = _read("index.html")
    voice = _section(html, "tab-voice")
    for marker in (
        "HA 语音助手", "打开 HA 语音助手", "原生 Assist", "慧尖语音",
        "stt.huijian_asr", "conversation.huijian_agent", "tts.huijian_speech",
    ):
        assert marker in voice
    assert "查看原生设置" not in voice and "把 Assist 放到桌面" not in voice
    # 手机桌面/系统语音指南必须用通用平台名，禁止再写回“一加 12”等具体机型。
    assert 'id="desktopEntry"' in voice
    for marker in ("安卓", "iPhone", "Assist for Android", "Start listening",
                   "Siri", "快捷指令", "语音控制", "Google Assistant"):
        assert marker in voice, marker
    assert "一加 12" not in voice and "OnePlus 12" not in voice
    assert "官方 App 内会直接唤起原生 Assist" in voice
    assert 'href="assistant.html"' in voice
    assert "HTTPS 下按住说话" in voice and "HTTPS 麦克风" in voice
    assert "手机系统录音机" not in voice and "自动改走系统录音机" not in voice
    assert "不需要 HTTPS" in voice and "手机原生录音器" in voice
    assert "不会修改你在 HA 中已有的 Assist 管道" in voice
    assert 'id="nativeAssistTabLink"' in voice and "data-native-assist" in voice
    assert "getUserMedia" not in voice and "holdMic" not in voice


def test_overview_has_phone_voice_entry_and_voice_page_links_to_models():
    html = _read("index.html")
    overview = _section(html, "tab-status")
    voice = _section(html, "tab-voice")
    assert 'id="nativeAssistHeroLink"' in overview and "data-native-assist" in overview
    assert 'href="assistant.html"' in overview
    assert "直接打开 HA 语音助手" in overview
    assert 'data-v2-goto="models"' in voice

    js = _read("js", "v2.js")
    assert 'voice: ["tab-voice"]' in js
    assert 'models: ["tab-settings", "tab-models", "tab-debug"]' in js
    assert 'backend: ["tab-backend"]' in js
    assert "voice: \"voice\"" in js and "mobile: \"voice\"" in js
    assert 'document.body.setAttribute("data-v2-top-tab", name);' in js
    assert 'closest("[data-v2-goto]")' in js
    assert 'setTopTab(name);' in js


def test_voice_web_does_not_hardcode_oneplus_model_name():
    """平台入口说明统一写“安卓”；不得再出现具体机型名。

    负向断言放宽为大小写不敏感的 `一加|OnePlus`，覆盖 index.html / assistant.html /
    js/*.js 全部文本（不再只查精确“一加 12”/“OnePlus 12”，避免变体漏网）。
    """
    targets = [WWW / "index.html", WWW / "assistant.html"]
    targets += sorted((WWW / "js").glob("*.js"))
    pat = re.compile(r"一加|OnePlus", re.IGNORECASE)
    for path in targets:
        text = path.read_text(encoding="utf-8")
        assert not pat.search(text), f"{path.name} 仍含具体机型名（一加/OnePlus）"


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
    assert "settings.insertBefore(legacyCard" not in js
    assert 'var insertAfter = legacyCard;' in js, "档案与 ICL 应紧跟大模型兜底卡片"
    assert 'insertAfter.parentNode.insertBefore(card, insertAfter.nextSibling);' in js
    backend_section = _section(html, "tab-backend")
    assert 'id="cardLlmLegacy"' in backend_section and 'id="llm_enabled"' in backend_section
    assert 'id="cardLlmLegacy"' not in _section(html, "tab-settings"), \
        "大模型开关和 STT/TTS/NLU 已拆成两个页签"

    llm_card = html[html.index('id="llm_enabled"'):]
    llm_card = llm_card[:llm_card.index("</section>")]
    assert "立即生效并自动保存" in llm_card
    lead = html[html.index('<section id="tab-backend"'):]
    lead = lead[:lead.index("</div>")]
    assert "改动即" in lead and "自动保存" in lead
    assert "常驻的「保存设置」" in lead


def test_save_bar_is_fixed_and_visible_on_models_and_backend_tabs():
    css = _read("css", "v2.css")
    js = _read("js", "v2.js")
    assert 'body[data-v2-top-tab="models"] .v2-engine-save,' in css
    assert 'body[data-v2-top-tab="backend"] .v2-engine-save { display: flex; }' in css
    head = css[css.index(".v2-engine-save {"):css.index("}", css.index(".v2-engine-save {"))]
    assert "position: fixed;" in head and "display: none;" in head
    assert "z-index: 60;" in head
    assert "body[data-v2-top-tab=\"models\"] .page," in css
    assert "body[data-v2-top-tab=\"backend\"] .page { padding-bottom: 96px; }" in css
    assert 'id="v2EngineSave"' in js
    assert '(document.querySelector(".page") || settings).appendChild(saveBar);' in js, \
        "保存条不在隐藏的 section 里，拆页后两页都能看到"


def test_lora_header_top_tabs_and_responsive_card_spacing():
    css = _read("css", "v2.css")
    html = _read("index.html")
    assert "position: sticky;" in css[css.index(".header {"):css.index("}", css.index(".header {"))]
    assert '<a class="v2-web-voice-link" id="webVoiceHeaderLink"' in html
    tabs = css[css.index(".v2-top-tabs {"):css.index("}", css.index(".v2-top-tabs {"))]
    assert "overflow-x: auto;" in tabs
    assert "@media (max-width: 760px)" in css
    media = css[css.index("@media (max-width: 760px)"):]
    assert "position: fixed;" not in media, "LoRa 风格不把主导航固定到底部"
    assert "grid-template-columns: repeat(5, minmax(0, 1fr));" not in media
    assert ".v2-top-tabs { width: 100%; max-width: 100%; margin-bottom: 12px; }" in media
    assert ".top-tab { min-height: 44px; padding: 0 14px; font-size: 12.5px; }" in media
    # 手机顶部原生语音快捷按钮收成 44px 圆形图标（LoRa 同款顶栏）。
    assert ".v2-web-voice-link { width: 44px; min-height: 44px; padding: 0;" in media
    assert ".v2-web-voice-link > span { display: none; }" in media
    assert "env(safe-area-inset-bottom, 0px)" in media
    # 手机卡片满宽 + LoRa 的 20px 圆角/14px 内边距；不再被底部导航占位。
    assert ".card { max-width: none; width: auto; margin: 0 0 10px; padding: 14px; border-radius: 20px; }" in media
    assert ".page { padding: 10px 13px calc(34px + env(safe-area-inset-bottom, 0px)); }" in media
    assert ".v2-page-lead h2 { font-size: 21px; }" in media
    assert ".v2-page-lead > p:not(.v2-kicker):not(.v2-save-lead) { display: none; }" in media
    # 服务状态行 → 可自动换列的 LoRa 状态瓦片。
    assert "#statusGrid {" in css
    assert "grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));" in css
    # 只有保存条固定在底部；toast 避让条。
    assert ".v2-engine-save {" in css
    assert "position: fixed;" in css[css.index(".v2-engine-save {"):css.index("}", css.index(".v2-engine-save {"))]
    assert 'body[data-v2-top-tab="models"] #toast,' in media
    assert 'body[data-v2-top-tab="backend"] #toast {' in media
    assert "bottom: calc(84px + env(safe-area-inset-bottom, 0px));" in media
    assert "#toast { bottom: calc(20px + env(safe-area-inset-bottom, 0px));" in media
    assert "input:not([type]), select, textarea { font-size: 16px; min-height: 44px; }" in media


def test_lora_style_assistant_mobile_flow():
    css = _read("css", "assistant.css")
    lora = css[css.index("LoRa 网关同源外壳"):]
    assert ".shell { width: min(1740px, calc(100% - 60px)); }" in lora
    topbar = lora[lora.index(".topbar {"):lora.index("}", lora.index(".topbar {"))]
    assert "position: sticky;" in topbar
    assert ".topbar-actions .manage-link {" in lora
    assert ".manage-label { display: none; }" in lora
    hero = lora[lora.index(".section-head.dispatch-head {"):lora.index("}", lora.index(".section-head.dispatch-head {"))]
    assert "display: flex;" in hero

    media = lora[lora.index("@media (max-width: 960px)"):]
    assert "height: auto;" in media and "overflow-y: auto;" in media
    assert ".dispatch-grid {" in media and "flex-direction: column;" in media
    task = media[media.index(".task-board {"):media.index("}", media.index(".task-board {"))]
    assert "flex: 0 0 auto;" in task
    assert "max-height: none;" in task
    assert ".context-rail {" in media and "position: static;" in media
    assert ".quick-rail { display: none; }" in media
    stack = media[media.index(".task-stack {"):media.index("}", media.index(".task-stack {"))]
    assert "max-height: min(46vh, 420px);" in stack
    assert ".status-chip { display: none; }" in lora


def test_readme_describes_web_and_native_voice_paths():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    # v1.7.13 起网页语音不做录音文件回退；README 的最终措辞由文档负责人同步，
    # 这里只钉网页语音入口与按住说话这条主路径，避免把已删除的备选写死。
    assert "网页语音" in readme and "按住说话" in readme
    assert "HTTP" in readme
    assert "HA Companion App" in readme or "Home Assistant Companion App" in readme
    assert "Assist" in readme and "慧尖语音" in readme
    assert "手机浏览器打开加载项" not in readme, "旧浏览器直取麦克风的不实承诺不得回潮"
    assert "HTTPS 前提" not in readme
    assert "PWA" not in readme


def test_mobile_compact_header_labels_and_status_tiles():
    html = _read("index.html")
    css = _read("css", "v2.css")
    assert '<span class="ver-detail">' in html
    assert html.count('class="label-detail"') >= 5
    brand = css[css.index(".brand-text {"):css.index("}", css.index(".brand-text {"))]
    assert "flex-wrap: nowrap;" in brand and "white-space: nowrap;" in brand
    assert ".ver-detail { display: none; }" in css
    assert ".label-detail { display: none; }" in css
    assert "grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 6px;" in css
    assert "#statusGrid .stat-val .pill {" in css


def test_mobile_assistant_is_compact_and_keeps_http_fallback_secondary():
    html = _read("assistant.html")
    js = _read("js", "assistant.js")
    css = _read("css", "assistant.css")
    assert "当前不是 HTTPS：网页内无法使用麦克风" in html
    assert "原生 Assist" in html and "键盘" in html
    assert "原始音频仅用于本次识别，不保存。高风险动作仍会先请你确认。" in html
    assert "系统录音机（备选）" not in js
    assert "text-size-adjust: 100%;" in css
    assert ".dispatch-grid { align-items: stretch; }" in css
    assert ".session-empty span { display: none; }" in css
    assert ".hold-key .hold-copy small { display: none; }" in css
    assert ".context-rail .context-block:nth-last-child(-n+2) { display: none; }" in css
