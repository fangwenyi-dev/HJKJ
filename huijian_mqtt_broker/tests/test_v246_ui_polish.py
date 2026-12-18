"""v2.4.6 UI 三连修（用户点报）。

1. 灯卡右上角开关太小（22px）→ 放大到 34px，图标 11→17。
2. 媒体详情「暂停」键看不见 —— 根因：HA_PAUSE_SVG 是**描边路径**
   （`M9 5v14 M15 5v14` 两条线段），而 `.media-btn svg` 只设了 fill、
   没有 stroke ⇒ 线段既无填充也无描边，永远不可见。播放三角是闭合路径
   （`M8 5v14l11-7Z`）所以只有暂停消失。
3. 顶栏标题「慧尖 LoRa 网关」→「慧尖科技」，版本号与之同一行。
"""
import pathlib
import re

WWW = pathlib.Path(__file__).resolve().parents[1] / "www"
JS = (WWW / "js" / "huijian.js").read_text(encoding="utf-8")
CSS = (WWW / "css" / "ha-devices.css").read_text(encoding="utf-8")
CSS_MAIN = (WWW / "css" / "huijian.css").read_text(encoding="utf-8")
HTML = (WWW / "index.html").read_text(encoding="utf-8")


# ── 1. 暂停图标必须同时给 fill 与 stroke ──────────────────────
def test_pause_icon_is_stroke_based():
    """钉住 PAUSE 的图形形态：它是两条线段，只能靠 stroke 显形。"""
    m = re.search(r"HA_PAUSE_SVG = '([^']+)'", JS)
    assert m, "找不到 HA_PAUSE_SVG"
    svg = m.group(1)
    assert "M9 5v14" in svg and "M15 5v14" in svg, "暂停图标不是两条竖线了，这条钉需复核"
    # 没有任何闭合区域（Z / l…Z），所以 fill 画不出东西
    assert "Z" not in svg, "若改成闭合路径，fill 才有效"


def test_media_btn_svg_sets_stroke():
    m = re.search(r"\.media-btn svg \{[^}]*\}", CSS)
    assert m, "找不到 .media-btn svg 规则"
    rule = m.group(0)
    assert "fill: currentColor" in rule
    assert "stroke: currentColor" in rule, "只给 fill 时暂停键又会看不见"
    assert "stroke-width" in rule


# ── 2. 方格开关尺寸 ────────────────────────────────────────────
def test_tile_power_is_tappable():
    m = re.search(r"\.ha-tile-power \{[^}]*\}", CSS)
    assert m, "找不到 .ha-tile-power"
    rule = m.group(0)
    w = int(re.search(r"width:\s*(\d+)px", rule).group(1))
    assert w >= 32, f"方格开关仅 {w}px，太小（用户点报）"
    svg = re.search(r"\.ha-tile-power svg \{[^}]*\}", CSS).group(0)
    icon = int(re.search(r"width:\s*(\d+)px", svg).group(1))
    assert icon >= 16, f"开关图标仅 {icon}px"


# ── 3. 标题与版本号同行 ───────────────────────────────────────
def test_brand_is_huijian_keji():
    assert "<h1>慧尖科技</h1>" in HTML, "标题没改成「慧尖科技」"
    assert "慧尖 LoRa 网关" not in HTML.split("</head>")[0], "标题栏仍残留旧名"


def test_brand_version_inline():
    m = re.search(r"\.brand-text \{[^}]*\}", CSS_MAIN)
    assert m, "找不到 .brand-text"
    assert "flex-direction: row" in m.group(0), "版本号要跟标题同一行（column 会换行）"
