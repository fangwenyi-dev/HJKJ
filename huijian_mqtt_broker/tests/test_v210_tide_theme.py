# -*- coding: utf-8 -*-
"""v2.10.2 潮汐仪表（夜潮 / 日潮）主题契约。

钉住四件事：明暗主题在绘制前恢复、顶栏切换器是真实可聚焦控件、
浅色主题只切视觉不改布局、偏好持久化失败时能安全回退。
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WWW = ROOT / "www"
INDEX = (WWW / "index.html").read_text(encoding="utf-8")
JS = (WWW / "js/huijian.js").read_text(encoding="utf-8")
BOOT = (WWW / "js/theme-boot.js").read_text(encoding="utf-8")
TIDE = (WWW / "css/tide.css").read_text(encoding="utf-8")
TIDE_CODE = re.sub(r"/\*.*?\*/", "", TIDE, flags=re.S)


def test_theme_boot_runs_before_styles_and_tide_loads_last():
    assert '<html lang="zh-CN" data-theme="dark">' in INDEX
    boot_at = INDEX.index('js/theme-boot.js?v=2.10.2"')
    assert boot_at < INDEX.index('css/huijian.css?v=2.10.2"'), "主题预置必须先于样式表"
    tide_at = INDEX.index('css/tide.css?v=2.10.2"')
    assert tide_at > INDEX.index('css/vivo-life.css?v=2.10.2"'), "潮汐覆盖层必须最后加载"
    assert "defer" not in INDEX and "async" not in INDEX


def test_theme_switch_is_a_real_accessible_control():
    tag = re.search(r'<button[^>]*id="themeToggle"[^>]*>', INDEX, re.S)
    assert tag, "顶栏缺少 themeToggle 按钮"
    tag_html = tag.group(0)
    assert 'type="button"' in tag_html
    assert 'role="switch"' in tag_html
    assert 'aria-checked="true"' in tag_html
    assert 'aria-label="暗色模式"' in tag_html
    assert "theme-option-dark" in INDEX and "theme-option-light" in INDEX
    assert "theme-ico" in INDEX and ">暗<" in INDEX and ">明<" in INDEX


def test_dark_and_light_tokens_exist_and_light_hides_star_layers():
    assert 'html[data-theme="dark"]' in TIDE
    assert 'html[data-theme="light"]' in TIDE
    for token in ("--tide-ink:", "--tide-card:", "--tide-accent:", "--tide-win-frame-bg:",
                  "--tide-win-sash-bg:"):
        assert TIDE.count(token) >= 2, f"夜潮/日潮都要定义 {token}"
    light_hide = re.search(
        r'html\[data-theme="light"\] \.star-bg,\s*\n'
        r'html\[data-theme="light"\] \.meteor-fx \{([^}]*)\}',
        TIDE,
    )
    assert light_hide and "display: none" in light_hide.group(1), "日潮隐藏星野/流星装饰"


def test_tide_is_an_overlay_and_does_not_touch_the_adaptive_grid():
    # 潮汐层可以为自己新开的读数区/平台区写 grid，但绝不能重写首页
    # #roomDeviceGrid 的自适应列规则（12 台设备的 5 列密度由那一处决定）。
    assert "repeat(auto-fill" not in TIDE_CODE, \
        "潮汐层只做视觉，不得重写 #roomDeviceGrid 的自适应列规则"
    assert not re.search(r"#roomDeviceGrid\s*\{", TIDE_CODE)
    assert ".win-sash" in TIDE_CODE and "win-frame" in TIDE_CODE, "真实窗扇必须有潮汐配色"
    assert "rotateX(" not in TIDE_CODE and "rotateY(" not in TIDE_CODE, \
        "窗扇开合角度仍由 JS 内联样式写，CSS 不另立规则"
    assert "#homePanel .room-grid .device-item:not(.ha-device) .ctrl-btn" in TIDE_CODE, \
        "主控键潮汐材质需限定在首页开窗器卡，勿污染平台页"


def test_theme_js_persists_with_fail_safe_and_has_startup_hook():
    assert "const THEME_STORAGE_KEY = 'huijian-theme';" in JS
    for fn in ("function currentTheme(", "function syncThemeUi(",
               "function applyTheme(", "function toggleTheme(", "function initTheme("):
        assert fn in JS, f"缺少主题函数 {fn}"
    assert "initTheme();" in JS
    assert "localStorage.setItem(THEME_STORAGE_KEY, next)" in JS
    assert "aria-checked" in JS and 'meta[name="theme-color"]' in JS
    # 存储不可用（隐私模式/被禁用）也不能阻断首屏或切换
    assert "catch (e)" in JS and "localStorage.getItem(THEME_STORAGE_KEY)" in JS
    assert "huijian-theme" in BOOT and "setAttribute('data-theme', theme)" in BOOT
    assert "catch (e)" in BOOT, "主题预置读取失败必须安全回退"


def test_theme_toggle_survives_narrow_header_without_breaking_actions():
    # 窄屏只保留切换器的当前档，但版本号（品牌字标纵向两行，不占横宽）与
    # 两个 36px 圆钮仍需同排显示；不得把切换器或版本号隐藏。
    assert "html[data-theme=\"dark\"] .theme-option-light" in TIDE
    assert "html[data-theme=\"light\"] .theme-option-dark" in TIDE
    assert not re.search(r"\.page > \.header \.ver \{ display: none; \}", TIDE), \
        "≤480 版本号应保留（品牌字标纵向排布），不再用隐藏版本来换顶栏宽度"
    assert "initTheme();" in JS.split("// ========== 启动 ==========")[-1], \
        "主题初始化必须挂在启动序列里"
