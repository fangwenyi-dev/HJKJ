# -*- coding: utf-8 -*-
"""v2.10.2 平台配置页潮汐设计回归。

钉住设计稿 v6 `沿用_移动端与平台配置` 的四类视觉语言：
编辑式页头（编号 + 大标题 + 四色调色板）、深绿玻璃主视觉、
暖琥珀提醒卡、以及按平台切换的强调色。平台原有功能/DOM 钩子不在本文件改动。
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WWW = ROOT / "www"
INDEX = (WWW / "index.html").read_text(encoding="utf-8")
TIDE = (WWW / "css/tide.css").read_text(encoding="utf-8")
PLAT = (WWW / "css/tide-platforms.css").read_text(encoding="utf-8")
PLAT_CODE = re.sub(r"/\*.*?\*/", "", PLAT, flags=re.S)

PANELS = ("huaweiPanel", "tuyaPanel", "applePanel", "vivoPanel", "weappPanel")
TITLES = ("把窗，<em>交给华为</em>", "让涂鸦，<em>读懂这扇窗</em>",
          "把窗，<em>带进「家庭」</em>", "把家，<em>装进 vivo</em>", "手边，<em>与远方</em>")
TABS = ("tab-huawei", "tab-tuya", "tab-apple", "tab-vivo", "tab-weapp")


def test_every_platform_panel_has_an_editorial_tide_header():
    assert INDEX.count('class="tide-platform-head"') == 5
    for panel, title in zip(PANELS, TITLES):
        start = INDEX.index(f'id="{panel}"')
        nxt = [INDEX.index(f'id="{p}"') for p in PANELS if INDEX.index(f'id="{p}"') > start]
        end = min(nxt) if nxt else INDEX.index('<div class="footer"')
        block = INDEX[start:end]
        assert 'class="tide-platform-head"' in block, f"{panel} 缺设计稿页头"
        assert title in block, f"{panel} 缺设计稿标题 {title}"
        assert "tide-ph-folio" in block and "tide-ph-palette" in block
        assert "tide-sw-moon" in block and "tide-sw-tide" in block
        assert "tide-sw-amber" in block and "tide-sw-coral" in block
        # 页头必须在原始根容器之前；不能塞进会被 render() innerHTML 覆盖的根里
        if panel != "weappPanel":
            root_id = panel.replace("Panel", "Root")
            assert block.index("tide-platform-head") < block.index(f'id="{root_id}"')


def test_platform_stylesheet_loads_last_and_scopes_all_five_panels():
    plat_at = INDEX.index("css/tide-platforms.css?v=2.11.0\"")
    tide_at = INDEX.index("css/tide.css?v=2.11.0\"")
    assert plat_at > tide_at, "平台覆盖层必须在 tide.css 之后加载"
    for panel in PANELS:
        assert f"#{panel}" in PLAT_CODE, f"平台样式缺 {panel} 作用域"
    assert ".oc-status-card" in PLAT_CODE
    assert "grid-template-columns: minmax(0, 1.55fr) minmax(0, 1fr)" in PLAT_CODE, \
        "桌面首屏应按设计稿把主视觉与接入状态左右并排"
    for name in ("huawei-life.js", "tuya-life.js", "apple-home.js", "vivo-life.js"):
        js = (WWW / "js" / name).read_text(encoding="utf-8")
        assert "card oc-card oc-status-card" in js, f"{name} 的状态卡缺少布局钩子"


def test_glass_tokens_hero_and_warm_alert():
    code = PLAT_CODE
    for token in ("--pf-accent:", "--pf-accent-rgb:", "--pf-hero:", "--pf-card:",
                  "--pf-warn:", "--pf-shadow:", "--pf-warn-border:"):
        assert token in code, f"缺设计稿材质令牌 {token}"
    assert "repeating-radial-gradient" in code, "主视觉/底色缺大弧线纹理"
    assert ".oc-hero" in code and ".weapp-hero" in code
    assert ".oc-card.oc-disclaimer" in code and "var(--pf-warn)" in code, \
        "协议提醒卡必须使用暖琥珀玻璃"
    assert "background-attachment: fixed" in code


def test_platform_page_background_hides_stars_and_uses_deep_tide_art():
    for tab in TABS:
        assert f".{tab}" in PLAT_CODE, f"缺平台页底色规则 .{tab}"
    assert ".star-bg" in PLAT_CODE and ".meteor-fx" in PLAT_CODE
    assert "opacity: 0 !important" in PLAT_CODE


def test_platform_specific_accents_and_primary_buttons():
    for panel, accent in (("huaweiPanel", "e6cba0"), ("tuyaPanel", "f0a37e"),
                          ("applePanel", "bcd4f6"), ("vivoPanel", "b9c7f5"),
                          ("weappPanel", "a6e8d4")):
        assert f"#{panel} {{\n    --pf-accent: #{accent};" in PLAT, \
            f"{panel} 的主强调色不是设计稿色值"
    assert ".btn-primary" in PLAT_CODE and "var(--pf-accent)" in PLAT_CODE
    assert "var(--pf-on-accent)" in PLAT_CODE


def test_responsive_platform_header_and_mobile_home_atmosphere():
    assert "@media (max-width: 900px)" in PLAT_CODE
    assert ".tide-ph-side { display: none; }" in PLAT_CODE
    # 手机首页按设计稿 04：无星点、淡淡的环线底色；仅隐藏可见度，不拆星野/流星节点
    mobile = TIDE[TIDE.index("掌间潮汐"):]
    assert "repeating-radial-gradient" in mobile and ".star-bg" in mobile
    assert "opacity: 0 !important" in mobile
