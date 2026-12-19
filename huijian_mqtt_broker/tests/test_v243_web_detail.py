"""v2.4.3：Web 详情页的两处界面缺陷（用户点报）+ 摆风左右补齐。

用户原话（2026-12-18）：
1. 「如图片中 白色部分」——风速下拉点开是一片白底列表。
2. 「摆风没有左右，现在只有开关。小程序现在都有上下和左右」。

根因（已核到行）：
· 白色弹层不是 CSS 没写，而是**页面没声明 color-scheme**：`.ha-select option` 的深色底
  在 Chrome/Edge(Windows) 的原生弹层里不生效，弹层按 `color-scheme` 绘制，缺省即浅色。
· 摆风不是"没做"：ha_bridge._ACTIONS.climate 早有 swing / swing_h 两个动作，
  api.py 也早已同时下发 swing_mode/swing_modes 与 swing_horizontal_mode/
  swing_horizontal_modes；**是前端只画了上下那一组**。
"""
import pathlib
import re

WWW = pathlib.Path(__file__).resolve().parents[1] / "www"
JS = (WWW / "js" / "huijian.js").read_text(encoding="utf-8")
CSS = (WWW / "css" / "huijian.css").read_text(encoding="utf-8")
CSS_HA = (WWW / "css" / "ha-devices.css").read_text(encoding="utf-8")


def _climate_detail() -> str:
    """截取详情页里 climate 相关的那一段（摆风/预设都在里面）。"""
    at = JS.index("const swingsV = d.swing_modes || [];")
    return JS[at:at + 1600]


# ── 1. 原生下拉的深色主题 ──────────────────────────────────────
def test_color_scheme_is_dark():
    """弹层白底的根因就在这里：页面必须声明 color-scheme: dark。"""
    m = re.search(r"html \{[^}]*\}", CSS)
    assert m, "找不到 html { } 规则"
    assert "color-scheme: dark" in m.group(0), "html 没声明 color-scheme: dark（原生下拉会白底）"


def test_select_option_still_dark():
    """双保险：option 自身底色保留（Firefox/部分安卓 WebView 认这条）。"""
    assert re.search(r"\.ha-select option \{[^}]*background", CSS_HA), "ha-select option 缺深色底"


# ── 2. 摆风：上下与左右各自成组，互不覆盖 ────────────────────────
def test_swing_renders_both_groups():
    seg = _climate_detail()
    assert "swing_horizontal_modes" in seg, "详情页没读左右摆风能力表"
    assert "haSwingChips('swing'" in seg, "缺上下摆风分组"
    assert "haSwingChips('swing-h'" in seg, "缺左右摆风分组"
    assert "上下" in seg and "左右" in seg, "两组缺可读标签"


def test_swing_horizontal_uses_its_own_service():
    """左右摆风必须走 set_swing_horizontal_mode——并进 swing 会覆盖上下状态。"""
    # v2.5.1：按钮分支已从 haHandleChange 搬到 haHandleAction（click）；
    # 取分支本体而不是选择器行（closest 列表里也出现 button[data-ha-swing-h]）。
    branch = "if (target.matches('button[data-ha-swing-h]'))"
    assert branch in JS, "缺左右摆风按钮分支"
    at = JS.index(branch)
    seg = JS[at:at + 420]
    assert "set_swing_horizontal_mode" in seg, "左右摆风没走独立服务"
    assert "swing_horizontal_mode" in seg, "参数名不是 swing_horizontal_mode"


def test_vertical_swing_button_kept():
    branch = "if (target.matches('button[data-ha-swing]'))"
    assert branch in JS, "缺上下摆风按钮分支"
    at = JS.index(branch)
    assert "set_swing_mode" in JS[at:at + 360], "上下摆风没走 set_swing_mode"


def test_legacy_select_swing_still_supported():
    """老面板/老缓存里可能还有 select 形态，别删。"""
    assert "select[data-ha-swing]" in JS, "删掉了旧的 select 摆风分支（向后不兼容）"


# ── 3. 预设（后端早就有，详情页此前没画）────────────────────────
def test_preset_chips_reuse_existing_handler():
    seg = _climate_detail()
    assert "preset_modes" in seg, "详情页没读预设能力表"
    assert "data-ha-preset-mode" in seg, "预设按钮没有复用已有的 data-ha-preset-mode 处理器"
    # 字段名必须是 preset_mode（api.py 下发的是这个，不是 preset）
    assert "d.preset_mode" in seg, "读错字段（api 下发 preset_mode）"
    assert "d.preset " not in seg, "用了不存在的 d.preset 字段"


def test_chip_row_styles_exist():
    assert ".sheet-chip-row" in CSS and ".sheet-row-label" in CSS, "缺分段行的样式"
