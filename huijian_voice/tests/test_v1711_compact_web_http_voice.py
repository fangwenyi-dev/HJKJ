# -*- coding: utf-8 -*-
"""v1.7.11：Web 管理紧凑多列与性能；v1.7.13 起网页语音取消录音文件回退。

根因回顾：
- 引擎页单列太长：模型档案卡 1448px（ICL 660px），整页 3977px；
- 页面卡顿：173 个 will-change 合成层、178 个持续动画、39 个 backdrop-filter；
- 用户裁定：网页语音不要录音文件/系统录音机回退。HTTPS 下按住说话、松手
  自动识别并发送；HTTP（非安全上下文）下浏览器不开放麦克风，页面只明确提示
  需要 HTTPS，并引导使用官方 App 原生 Assist 或键盘输入。
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WWW = ROOT / "www"


def _read(*parts: str) -> str:
    return (WWW.joinpath(*parts)).read_text(encoding="utf-8")


def test_models_and_backend_use_responsive_two_three_column_card_grid():
    html = _read("index.html")
    css = _read("css", "v2.css")
    js = _read("js", "v2.js")
    for card_id in ("cardStt", "cardTts", "cardNlu", "cardLlmLegacy",
                    "cardModelPackages"):
        assert f'id="{card_id}"' in html, card_id
    assert 'id="cardModelOps"' not in html, "热操作已并入模型包卡片，不再单独占一张卡"
    assert "@media (min-width: 900px)" in css
    assert "grid-template-columns: repeat(2, minmax(0, 1fr));" in css
    assert "@media (min-width: 1100px)" in css
    assert "grid-template-columns: repeat(3, minmax(0, 1fr));" in css
    assert ".page { max-width: 1800px; padding: 18px 30px 48px; }" in css
    assert "#tab-backend.on > #cardLlmLegacy," in css
    assert "#tab-backend.on > #v2LlmManager { grid-column: 1 / -1; }" in css
    assert "#tab-settings.on > #cardNlu { grid-column: 1 / -1; }" in css
    assert "#tab-settings.on { grid-template-columns: repeat(2, minmax(0, 1fr)); }" in css
    assert "#tab-models.on > #cardModelPackages { grid-column: 1 / -1; }" in css
    assert "grid-column: span 2;" not in css, "模型页不再用 2/3 列错位排列"
    assert "#tab-status.on > .v2-hero-voice { grid-column: 1 / -1; }" in css
    # 多后端档案只在「大模型后端」页，紧接大模型兜底卡；模型页不再承载它。
    assert '<section id="tab-backend"' in html
    assert 'var insertAfter = legacyCard;' in js
    assert "insertAfter.parentNode.insertBefore(card, insertAfter.nextSibling);" in js
    assert "settings.insertBefore(legacyCard" not in js
    # 模型档案内部两列在 760px 以下才塌成一列（宽屏 2/3 宽仍保持两列）。
    mobile = css[css.index("@media (max-width: 760px)"):]
    assert ".v2-llm-layout { grid-template-columns: 1fr; }" in mobile
    narrow = css[css.index("@media (max-width: 1000px)"):css.index("@media (max-width: 760px)")]
    assert ".v2-llm-layout { grid-template-columns: 1fr; }" not in narrow


def test_icl_is_collapsed_high_advanced_as_default():
    js = _read("js", "v2.js")
    assert '<details class="v2-icl-details">' in js
    assert '<summary class="v2-icl-summary">' in js
    assert 'id="v2IclSummary"' in js
    assert "function renderIclSummary()" in js
    css = _read("css", "v2.css")
    assert ".v2-icl-details {" in css and ".v2-icl-summary {" in css
    assert '.v2-disclosure::after { content: "展开"; }' in css
    assert '.v2-icl-details[open] .v2-disclosure::after { content: "收起"; }' in css


def test_models_page_keeps_one_flow_and_folds_advanced_tools():
    """语音模型页整理：STT/TTS 并排、NLU 与模型包整行；NLU 高级 JSON 与
    调试工具默认收起；热操作并入模型包，不再留下孤立的小卡片。
    """
    html = _read("index.html")
    css = _read("css", "v2.css")
    adv = html[html.index('<details class="v2-advanced-details">'):]
    adv = adv[:adv.index("</details>")]
    for field in ("nlu_corr", "sat_areas"):
        assert f'id="{field}"' in adv, f"高级字段 {field} 应在折叠层内"
    assert '<details class="v2-debug-details">' in html
    dbg = html[html.index('<details class="v2-debug-details">'):]
    dbg = dbg[:dbg.index("</details>")]
    for tool in ("funnelBtn", "dbgBtn", "ttsBtn"):
        assert f'id="{tool}"' in dbg, f"调试工具 {tool} 应在折叠层内"
    pkg = html[html.index('<div class="card" id="cardModelPackages">'):]
    pkg = pkg[:pkg.index("</section>")]
    assert 'id="reloadBtn"' in pkg and 'id="reloadMsg"' in pkg
    assert 'id="cardModelOps"' not in html
    for rule in (
        ".v2-advanced-details > summary {",
        ".v2-debug-summary {",
        ".v2-debug-grid { display: grid;",
        "#tab-settings.on > #cardNlu { grid-column: 1 / -1; }",
        "#tab-models.on > #cardModelPackages { grid-column: 1 / -1; }",
    ):
        assert rule in css, f"语音模型页整理规则缺失：{rule}"


def test_performance_mode_removes_star_layers_animations_and_backdrop_filters():
    css = _read("css", "v2.css")
    for rule in (
        ".star-bg *, .star-bg *::before, .star-bg *::after { animation: none !important; }",
        ".star-bg i, .star-bg .planet, .star-bg .orbit-wrap, .star-bg .meteor { will-change: auto !important; }",
        ".star-bg .meteor { display: none !important; }",
        ".brand-logo, .brand-logo::before, main > section.on { animation: none !important; }",
        "body, body * { -webkit-backdrop-filter: none !important; backdrop-filter: none !important; }",
        ".card {\n    background: linear-gradient(160deg, rgba(12, 33, 56, .94), rgba(10, 26, 48, .92));",
    ):
        assert rule in css, f"缺少性能根因覆盖：{rule}"
    # 静态星野可以保留，但所有会创建常驻层的动画/模糊必须被覆盖。
    assert ".star-bg { contain: strict; }" in css


def test_header_overview_and_voice_tab_keep_both_voice_paths():
    html = _read("index.html")
    assert 'id="webVoiceHeaderLink"' in html
    assert 'id="webVoiceHeroLink"' in html
    assert 'id="webVoiceTabLink"' in html
    assert html.count('href="assistant.html"') >= 3
    assert "手机语音 · HA 自带语音助手" in html
    assert "手机原生录音器" in html
    # 当前官方 Android App 已用原生录音器；网页麦克风在 HTTP 下仍受限，两者要区分。
    assert "所以当前 HTTP 的 HA 地址也能用" not in html
    assert "不需要 HTTPS" in html


def test_web_voice_removed_system_recorder_and_shows_https_guidance_on_http():
    html = _read("assistant.html")
    js = _read("js", "assistant.js")
    css = _read("css", "assistant.css")
    assert 'id="micHttpsNotice"' in html
    assert "当前不是 HTTPS：网页内无法使用麦克风" in html
    assert "系统录音机" not in html and "仅作备选" not in html
    assert not re.search(r'<input[^>]*id="systemRecorderInput"[^>]*>', html)
    assert not re.search(r'<input[^>]*type=["\']file["\'][^>]*>', html)
    assert " capture" not in html
    assert "function canUseDirectMic()" in js
    assert "window.isSecureContext === false" in js
    assert "state.micUnsupported = !canUseDirectMic();" in js
    assert "dom.holdMic.addEventListener('click', onHoldClick);" in js
    assert "function onHoldClick()" in js
    assert "function showMicGuidance()" in js
    assert "网页麦克风需要 HTTPS" in js
    assert "原生 Assist" in js and "键盘" in js
    # 录音文件回退的整条链路（文件选择/解码/上传）不得回潮。
    for gone in (
        "openRecorderPicker", "decodeAudioFile", "handleRecordedFile",
        "onSystemRecorderChange", "recordedFileErrorMessage",
        "systemRecorderInput", "httpRecorderNotice", "OfflineAudioContext",
        "decodeAudioData", "TARGET_SAMPLE_RATE", "await uploadRecording(wavBlob, epoch, controller)",
    ):
        assert gone not in js, f"录音文件回退残留：{gone}"
    assert ".mic-notice" in css
    assert ".hold-key.mic-unsupported" in css
    assert ".recorder-fallback" not in css
    assert ".hold-key.fallback-recorder" not in css


def test_web_voice_sends_recognized_text_immediately_and_keeps_risky_confirm():
    js = _read("js", "assistant.js")
    assert "if (!submitTurn(text, { origin: 'voice' })) showRecognition(text);" in js
    assert "高风险动作的确认环在服务端/任务卡里" in js
    assert "松开后自动识别并发送" in js
    html = _read("assistant.html")
    assert "原始音频仅用于本次识别，不保存。高风险动作仍会先请你确认。" in html
