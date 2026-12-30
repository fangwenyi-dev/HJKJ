# -*- coding: utf-8 -*-
"""v2.11.0 星辰大海产品化回归：定调、覆盖层顺序、晨昏双相与手机端紧凑化。

钉住这轮用户点名的四件事：
1) 设计先定调：深夜星海（dark）与晨海（light）共用一套星海材质，不再混入
   潮汐的米色日潮/墨绿夜潮作为最终视觉；
2) 小程序页（#weappPanel）也在星海材质内；五个平台页调色板改称星白/星蓝；
3) 手机端顶栏「网关概览」拉伸填满品牌与操作钮间的空档；开窗器卡收紧
   到约 200px，但 SN / 状态 / 速度力度 / 滑杆 / 控制键全部保留；
4) 常驻毛玻璃仍为 0；星海玻璃只用透明渐变实现，不牺牲性能口径。
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WWW = ROOT / "www"
INDEX = (WWW / "index.html").read_text(encoding="utf-8")
JS = (WWW / "js/huijian.js").read_text(encoding="utf-8")
BOOT = (WWW / "js/theme-boot.js").read_text(encoding="utf-8")
STARSEA = (WWW / "css/starsea.css").read_text(encoding="utf-8")
STARSEA_CODE = re.sub(r"/\*.*?\*/", "", STARSEA, flags=re.S)
VERSION = "2.11.0"


def test_starsea_is_the_final_overlay_and_survives_theme_boot():
    assert '<html lang="zh-CN" data-theme="dark">' in INDEX
    links = re.findall(r'<link rel="stylesheet" href="([^"]+)"', INDEX)
    assert links[-1].startswith("css/starsea.css?v="), "星海层必须是最后一张样式表"
    assert f"css/starsea.css?v={VERSION}" in INDEX
    assert INDEX.index("css/tide.css?v=" + VERSION) < INDEX.index("css/tide-platforms.css?v=" + VERSION)
    assert INDEX.index("css/tide-platforms.css?v=" + VERSION) < INDEX.index("css/starsea.css?v=" + VERSION)
    assert INDEX.index('js/theme-boot.js?v=' + VERSION) < INDEX.index('css/huijian.css?v=' + VERSION)
    assert "defer" not in INDEX and "async" not in INDEX
    assert "setAttribute('data-theme', theme)" in BOOT
    assert "catch (e)" in BOOT


def test_tone_is_set_before_skin_night_and_dawn_share_one_system():
    assert "定调" in STARSEA or "晨昏双相" in STARSEA
    assert 'html[data-theme="dark"] body {' in STARSEA
    assert 'html[data-theme="light"] body {' in STARSEA
    for token in ("--tide-ink:", "--tide-card:", "--tide-accent:", "--tide-line:",
                  "--tide-win-frame-bg:", "--tide-win-sash-bg:"):
        assert STARSEA.count(token) >= 2, f"深夜/晨海都要定义 {token}"
    # 夜晚：深海蓝；清晨：晨雾纸白 + 浅海蓝，不能用旧日潮的米色系统。
    night = STARSEA[STARSEA.index('html[data-theme="dark"] body {'):]
    assert "background-color: #040916" in night[:400]
    day = STARSEA[STARSEA.index('html[data-theme="light"] body {'):]
    assert "background-color: #eef6fc" in day[:500]
    assert "#f0ebdf" not in STARSEA_CODE
    # 星海特征：星尘层、行星弧、银河带
    assert 'html[data-theme="dark"] .star-bg .starsea-dust' in STARSEA
    assert "radial-gradient(1.2px 1.2px at 18px 28px" in STARSEA
    assert "planet" in STARSEA or 'star-bg::after' in STARSEA
    assert 'class="starsea-dust"' in INDEX
    # 用户点名的「小程序这个 web 界面」在覆盖层内有明确的最终材质。
    for theme in ("dark", "light"):
        assert f'html[data-theme="{theme}"] #weappPanel' in STARSEA, \
            f"微信小程序页缺少 {theme} 星海配色"
        assert f'html[data-theme="{theme}"] :is(#huaweiPanel, #tuyaPanel, #applePanel, #vivoPanel, #weappPanel)' in STARSEA


def test_starsea_is_visual_only_and_keeps_the_performance_contract():
    assert "#roomDeviceGrid" not in STARSEA_CODE, "星海层不得重写首页自适应网格"
    assert "repeat(auto-fill" not in STARSEA_CODE
    # 既有口径：idle backdrop=0，仅网关概览展开时允许 tide.css 的单个 blur。
    assert not re.search(r"backdrop-filter:\s*blur", STARSEA_CODE), \
        "星海层卡片的通透感由透明渐变实现，不得常驻 backdrop-filter: blur"
    assert not re.search(r"will-change\s*:", STARSEA_CODE)
    assert "animation:" not in STARSEA_CODE or "animation: none" in STARSEA_CODE
    # 控制契约不被重写：只改高度/圆角/底色，不改 3/4 等分网格列数。
    assert "#homePanel .room-grid .device-item:not(.ha-device) .ctrl-btn" in STARSEA_CODE
    assert "aspect-ratio" not in STARSEA_CODE


def test_mobile_header_absorbs_the_old_gap_and_cards_are_compacted():
    mobile = STARSEA[STARSEA.index("手机端专用"):]
    assert "flex: 1 1 auto; min-width: 0; justify-content: flex-start;" in mobile, \
        "网关概览必须拉伸填满品牌与操作钮之间的空隙"
    assert "#gwOverviewBtn .gw-overview-chev { margin-left: auto; }" in mobile
    assert "html[data-theme] .page > .header .actions { margin-left: 0; flex: 0 0 auto; }" in mobile
    # 卡片：244.7 → 约 200px 的结构来源（行高、padding、hero/window、状态与按钮）。
    for token in ("padding: 9px 10px 8px;", "margin-top: 5px; gap: 8px;",
                  "width: 36px; height: 46px;", "font-size: 34px; line-height: .86;",
                  "font-size: 9.5px; line-height: 1.2;", "> .dev-controls { margin-top: 6px; gap: 4px; }",
                  ".ctrl-btn { height: 36px; border-radius: 10px; }"):
        assert token in mobile, f"手机端卡片收紧规则缺失: {token}"
    # 触控尺寸不能因为压缩回退：控制键保持 36px 高，桌面 44px 不变；
    # 开窗器卡 44px 的滑杆与齿轮/改名 24px 命中区仍在。
    assert "height: 36px" in mobile and "width: 24px; height: 24px; min-height: 24px;" in mobile
    # 桌面端不受手机专用规则影响（这些规则在 max-width: 640 块内）。
    block_at = STARSEA.index("手机端专用")
    assert "@media (max-width: 640px)" in STARSEA[block_at:]
    assert "html[data-theme] .page > .header #gwOverviewBtn" in STARSEA[block_at:]


def test_wechat_and_five_platforms_use_the_starsea_palette_names():
    assert INDEX.count('class="tide-ph-palette"') == 5
    assert INDEX.count('</i>星白</span>') == 5 and INDEX.count('</i>星蓝</span>') == 5
    assert "月白" not in INDEX and "潮青" not in INDEX
    for label in ("星白", "星蓝", "琥珀", "珊瑚"):
        assert (WWW / "index.html").read_text(encoding="utf-8").count(label) >= 5
    # 小程序页头/hero 必须仍存在（只换视觉，不删平台布局/功能节点）
    start = INDEX.index('id="weappPanel"')
    block = INDEX[start:INDEX.index('id="huaweiPanel"')]
    for anchor in ('class="tide-platform-head"', "手边，<em>与远方</em>", 'class="card weapp-hero"',
                   'id="remoteCard"', 'class="hub-qr"'):
        assert anchor in block, f"小程序页缺少功能/结构锚: {anchor}"


def test_theme_names_and_meta_colors_follow_the_tone():
    for text in ("当前：深夜星海 · 点击切换到晨海", "当前：晨海 · 点击切换到深夜星海"):
        assert text in JS, f"主题切换 title 未对齐定调: {text}"
    assert "'#040916' : '#eef6fc'" in JS
    assert '当前：深夜星海 · 点击切换到晨海' in INDEX
    assert '<meta name="theme-color" content="#040916">' in INDEX
    assert "深夜星海" in (WWW / "js/theme-boot.js").read_text(encoding="utf-8")
