# -*- coding: utf-8 -*-
"""v1.7.11：Web 管理紧凑多列与性能、HTTP 可用网页语音回退。

根因回顾：
- 引擎页单列太长：模型档案卡 1448px（ICL 660px），整页 3977px；
- 页面卡顿：173 个 will-change 合成层、178 个持续动画、39 个 backdrop-filter；
- HTTP（非安全上下文）浏览器不提供麦克风 API，HA App 原生 Assist 在部分
  Android + HTTP 连接下也会失败；网页语音必须改成“系统录音机 → 本地转 WAV →
  同一 /api/voice/web/stt → turn”的可落地路径。
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WWW = ROOT / "www"


def _read(*parts: str) -> str:
    return (WWW.joinpath(*parts)).read_text(encoding="utf-8")


def test_engine_uses_responsive_two_three_column_card_grid():
    html = _read("index.html")
    css = _read("css", "v2.css")
    js = _read("js", "v2.js")
    for card_id in ("cardStt", "cardTts", "cardNlu", "cardLlmLegacy",
                    "cardModelPackages", "cardModelOps"):
        assert f'id="{card_id}"' in html, card_id
    assert "@media (min-width: 900px)" in css
    assert "grid-template-columns: repeat(2, minmax(0, 1fr));" in css
    assert "@media (min-width: 1100px)" in css
    assert "grid-template-columns: repeat(3, minmax(0, 1fr));" in css
    assert ".page { max-width: 1800px; padding: 18px 30px 48px; }" in css
    assert "#tab-settings.on > #v2LlmManager { grid-column: span 2; }" in css
    assert "#tab-models.on > #cardModelPackages { grid-column: span 2; }" in css
    assert "#tab-status.on > .v2-hero-voice { grid-column: 1 / -1; }" in css
    # 多后端档案必须在 NLU 之后插入 DOM，三列时才能与 NLU 同排、两列时整行留下。
    assert 'var nluCard = el("cardNlu");' in js
    assert "var insertAfter = nluCard || legacyCard;" in js
    assert "insertAfter.parentNode.insertBefore(card, insertAfter.nextSibling);" in js
    assert "settings.insertBefore(legacyCard" in js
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
    assert "手机语音 · 原生录音" in html
    assert "手机原生录音器" in html
    # 当前官方 Android App 已用原生录音器；网页麦克风在 HTTP 下仍受限，两者要区分。
    assert "所以当前 HTTP 的 HA 地址也能用" not in html
    assert "不需要 HTTPS" in html


def test_web_voice_has_system_recorder_http_fallback_and_no_https_requirement():
    html = _read("assistant.html")
    js = _read("js", "assistant.js")
    css = _read("css", "assistant.css")
    assert 'id="httpRecorderNotice"' in html
    assert "当前是 HTTP 地址，浏览器不开放直接麦克风" in html
    assert "无需 HTTPS" in html
    assert "系统录音机" in html
    rec = re.search(r'<input[^>]*id="systemRecorderInput"[^>]*>', html)
    assert rec and "file" in rec.group(0) and "audio/*" in rec.group(0) and "capture" in rec.group(0)
    assert "function canUseDirectMic()" in js
    assert "window.isSecureContext === false" in js
    assert "state.httpRecorder = !FILE_MODE && !canUseDirectMic();" in js
    assert "dom.holdMic.addEventListener('click', openRecorderPicker);" in js
    assert "function openRecorderPicker()" in js
    assert "dom.systemRecorderInput.click();" in js
    assert "function decodeAudioFile(file)" in js
    assert "decodeCtx.decodeAudioData" in js
    assert "OfflineAudioContext" in js
    assert "TARGET_SAMPLE_RATE = 16000" in js
    assert "encodeWav([rendered.getChannelData(0)], TARGET_SAMPLE_RATE)" in js
    assert "function onSystemRecorderChange()" in js
    assert "handleRecordedFile(file)" in js
    assert "function recordedFileErrorMessage(error)" in js
    assert "WAV/M4A" in js
    assert "await uploadRecording(wavBlob, epoch, controller)" in js
    assert ".recorder-fallback" in css
    assert ".hold-key.fallback-recorder" in css


def test_web_voice_sends_recognized_text_immediately_and_keeps_risky_confirm():
    js = _read("js", "assistant.js")
    assert "if (!submitTurn(text, { origin: 'voice' })) showRecognition(text);" in js
    assert "高风险动作的确认环在服务端/任务卡里" in js
    assert "松开后直接识别并发送" in js
    html = _read("assistant.html")
    assert "识别后直接发送；开窗、解锁等高风险动作仍会先请你确认" in html
