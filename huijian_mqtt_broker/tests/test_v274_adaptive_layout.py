# -*- coding: utf-8 -*-
"""v2.7.4：开窗器/媒体/空调卡片自适应与手机端顶栏单行滚动。"""
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
WWW = ROOT / "www"
MAIN_CSS = (WWW / "css" / "huijian.css").read_text(encoding="utf-8")
HA_CSS = (WWW / "css" / "ha-devices.css").read_text(encoding="utf-8")
TAB_CSS = (WWW / "css" / "huawei-life.css").read_text(encoding="utf-8")
TAB_JS = (WWW / "js" / "huawei-life.js").read_text(encoding="utf-8")


def test_opener_grid_is_auto_filled_not_fixed_four_or_three():
    assert "grid-template-columns: repeat(auto-fill, minmax(min(250px, 100%), 1fr));" in MAIN_CSS
    assert "grid-template-columns: repeat(4, minmax(0, 1fr));" not in MAIN_CSS
    # 旧 1450/980 断点的 3/2 列写死不能残留，否则会盖掉自适应列数。
    assert ".room-grid { grid-template-columns: repeat(3" not in MAIN_CSS
    assert "#roomDeviceGrid { grid-template-columns: repeat(3" not in MAIN_CSS
    assert "#roomDeviceGrid { grid-template-columns: repeat(2, minmax(0, 1fr)); }" not in MAIN_CSS
    # 手机端仍保持两列，不让 250px 的最小宽度把手机降成单列。
    assert "#roomDeviceGrid { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; }" in MAIN_CSS


def test_media_and_climate_share_two_base_columns():
    # 截图基线：1590 下基列 180.33，大卡各占 2 列=373px；媒体以前是 1527 整行。
    assert ".bento-climate { grid-column: span 2;" in HA_CSS
    blocks = HA_CSS.split(".device-item.ha-media-row {")[1:]
    media = next(
        block for block in blocks
        if 'grid-column: span 2;' in block[:160] and '"dot ico info ctl"' in block[:600]
    )
    assert "grid-column: span 2;" in media
    # 媒体内部改成紧凑两行，不再按整行 6 列排（否则在 373px 会挤出卡片）。
    assert '"dot ico info ctl"' in media
    assert '"dot ico mid mid"' in media
    assert ".hmr-vol { grid-area: vol; display: none; }" in HA_CSS


def test_mobile_platform_tabs_are_single_line_horizontal_scroll():
    base_block = TAB_CSS[:TAB_CSS.index(".top-tab:hover")]
    assert "flex-wrap: nowrap;" in base_block
    assert "overflow-x: auto;" in base_block
    assert "white-space: nowrap;" in base_block
    # 旧手机规则 flex:1 把每个页签挤到一字宽、中文竖排，栏高被撑爆。
    assert "flex: 1 1 0;" not in TAB_CSS
    assert "scrollIntoView" in TAB_JS
    assert "tabsBar.scrollWidth > tabsBar.clientWidth" in TAB_JS
