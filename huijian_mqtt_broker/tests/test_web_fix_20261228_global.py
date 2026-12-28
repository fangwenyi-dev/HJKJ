# -*- coding: utf-8 -*-
"""v2.9.3 Web 全量复核补丁：公共无障碍层、页签语义、无 JS 提示与安全头。

这些断言只钉“结构/存在性/危险的回归方向”，真实键盘与读屏行为由本地
Edge Headless 探针复核；CI 不需要浏览器依赖。
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WWW = ROOT / "www"
INDEX = (WWW / "index.html").read_text(encoding="utf-8")
CSS = (WWW / "css" / "huijian.css").read_text(encoding="utf-8")
HUAWEI_CSS = (WWW / "css" / "huawei-life.css").read_text(encoding="utf-8")
A11Y = (WWW / "js" / "a11y.js").read_text(encoding="utf-8")
HUIJIAN_JS = (WWW / "js" / "huijian.js").read_text(encoding="utf-8")
INGRESS = (ROOT / "ingress.conf").read_text(encoding="utf-8")
RUN_SH = (ROOT / "run.sh").read_text(encoding="utf-8")


def test_home_and_platform_tabs_have_complete_aria_contract():
    assert 'id="homePanel" role="tabpanel" aria-labelledby="tabHome"' in INDEX
    assert 'id="tabHome"' in INDEX
    assert 'aria-controls="homePanel"' in INDEX
    for panel, tab in (
        ("huaweiPanel", "tabHuawei"),
        ("tuyaPanel", "tabTuya"),
        ("applePanel", "tabApple"),
        ("vivoPanel", "tabVivo"),
        ("weappPanel", "tabWeapp"),
    ):
        assert f'id="{panel}"' in INDEX
        assert f'id="{tab}"' in INDEX
        # 面板必须既能被读屏知道与哪个 tab 关联，也必须是 tabpanel。
        start = INDEX.index(f'id="{panel}"')
        segment = INDEX[max(0, start - 220):start + 160]
        assert 'role="tabpanel"' in segment
        assert f'aria-labelledby="{tab}"' in segment


def test_a11y_script_is_loaded_after_all_page_scripts_and_implements_modal_contract():
    assert 'js/a11y.js?v=' in INDEX
    assert INDEX.index("js/a11y.js?v=") > INDEX.index("js/vivo-life.js?v=")
    assert INDEX.index("js/a11y.js?v=") < INDEX.index("</body>")

    for needle in (
        "DIALOG_SELECTOR",
        'aria-modal="true"',
        "document.body.children",
        "setAttribute('inert'",
        "setAttribute('aria-hidden'",
        "onDocumentKeydown",
        "event.key === 'Tab'",
        "focusFirstInDialog",
        "ArrowLeft",
        "ArrowRight",
        "Home",
        "End",
        "syncTabs",
        "MutationObserver",
    ):
        assert needle in A11Y, f"a11y.js 缺少模态/页签契约：{needle}"

    # 背景锁定必须排除 toast，否则成功/失败回执被移出无障碍树。
    assert ".toast" in A11Y
    # 应给旧浏览器/宿主保留聚焦节流，不能只依赖 inert。
    assert "focusin" in A11Y
    assert "previousFocus" not in A11Y


def test_home_panel_is_hidden_by_css_when_another_workspace_is_active():
    for cls in ("tab-huawei", "tab-tuya", "tab-apple", "tab-vivo", "tab-weapp"):
        assert f"body.{cls} #homePanel" in CSS
    assert "#homePanel" in CSS
    assert "display: none !important;" in CSS


def test_noscript_fallback_and_mobile_tab_touch_target_are_present():
    assert "<noscript>" in INDEX
    assert "noscript-warning" in INDEX
    assert "需要启用 JavaScript" in INDEX
    assert ".noscript-warning" in CSS
    mobile = HUAWEI_CSS[HUAWEI_CSS.index("@media (max-width: 640px)"):]
    assert "min-height: 44px;" in mobile
    assert ".top-tab" in mobile


def test_home_css_contrast_and_config_table_wrap_fixes_are_pinned():
    assert "rgba(148, 163, 184, .86)" in CSS
    assert "rgba(148, 163, 184, .66)" not in CSS
    assert ".search-box input::placeholder { color: rgba(148, 163, 184, .86); }" in CSS
    assert ".scene-source { color: rgba(148, 163, 184, .86);" in (
        WWW / "css" / "ha-devices.css"
    ).read_text(encoding="utf-8")
    assert "table-layout: fixed;" in CSS
    assert "overflow-wrap: anywhere;" in CSS


def test_nginx_security_headers_and_gzip_are_in_both_copies():
    for text, label in ((INGRESS, "ingress.conf"), (RUN_SH, "run.sh")):
        assert "gzip on;" in text, label
        assert "gzip_types text/plain text/css application/javascript application/json image/svg+xml;" in text, label
        assert 'add_header X-Content-Type-Options "nosniff" always;' in text, label
        assert 'add_header Referrer-Policy "no-referrer" always;' in text, label
        assert 'add_header Permissions-Policy "camera=(), microphone=(), geolocation=()" always;' in text, label
        assert "frame-ancestors 'self'" in text, label
        assert "add_header X-Frame-Options" not in text.split("location / {", 1)[1].split("}", 1)[0], (
            label + " 不能在根 location 使用 X-Frame-Options"
        )
        # 页面仍必须禁缓存；静态资源版本 query 是旧的防缓存方式，不因 gzip 改动。
        assert 'add_header Cache-Control "no-store" always;' in text, label


def test_static_security_policy_allows_local_inline_handlers_and_data_images():
    root_block = INGRESS.split("location / {", 1)[1].split("}", 1)[0]
    assert "frame-ancestors 'self'" in root_block
    assert "script-src 'self' 'unsafe-inline'" in root_block
    assert "style-src 'self' 'unsafe-inline'" in root_block
    assert "img-src 'self' data: blob: https: http:" in root_block
    assert "object-src 'none'" in root_block


def test_inherited_child_area_is_distinguished_from_explicit_area_in_ui():
    assert "data-room-inherited" in HUIJIAN_JS
    assert "d.area_inherited === true" in HUIJIAN_JS
    assert "继承自父设备" in HUIJIAN_JS
    assert "跟随父设备（继承）" in HUIJIAN_JS
    assert "let selected = inherited ? '' : currentArea;" in HUIJIAN_JS
    assert "已保持跟随父设备区域" in HUIJIAN_JS
