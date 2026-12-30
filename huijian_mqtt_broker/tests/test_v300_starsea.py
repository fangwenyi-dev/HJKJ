# -*- coding: utf-8 -*-
"""v3.0.0 视觉修正（用户 2026-12-30 反馈）回归：

- 开窗器卡恢复「窗景 + 大读数 + 位置」同一排；窗景按可用宽度分档缩放，
  圆钮、卡片尺寸仍沿用 v2.9.5 的等分网格；
- 手机端灯等 HA 方格卡的列/行间距改为 16px，并取消 ≤560px 的 min-height:120px
  对格卡的撑宽——否则卡片固定 120px 宽会把列间距挤没并溢出三列网格；
- 手机端隐藏「房间同步自 HA 区域」以及「全屋设备/摘要/搜索框」，筛选按钮保留；
- 手机端开窗器卡为正方形（1:1），卡面只留名称、窗景/位置、位置滑杆、主控圆钮；
  房间芯片、SN、状态行、速度/力度摘要退到设置层；556–640px 改为三列保持卡宽。
- 手机端统一 6 级字号阶梯（10/11/12/14/16/26）；网关概览压缩标题/摘要/网关行/
  配对按钮，四个状态在所有 ≤640px 宽度固定 2×2 等宽等格（≤360px 不再单列）。
- 顶栏收紧为小字号紧凑导航：品牌 13 / 导航与筛选 11 / 房间名与计数 10 /
  版本 9 / Beta 上标 8；≤360px 再降到 12/10/9/8/7；并同步收紧页签高度、
  品牌/图标按钮高度与各导航栏之间的上下间距。

3.0.0 发布回归：本文件锁定从 2.12.0 之后进入 3.0.0 的最终手机端视觉/排版契约；
3.0.1 追加实机反馈修复：网关概览按内容定宽、单档明暗圆形与下载/刷新图标同尺寸。
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WWW = ROOT / "www"
INDEX = (WWW / "index.html").read_text(encoding="utf-8")
JS = (WWW / "js/huijian.js").read_text(encoding="utf-8")
VIEWS = (WWW / "css/starsea-views.css").read_text(encoding="utf-8")
STARSEA = (WWW / "css/starsea.css").read_text(encoding="utf-8")


def test_window_visual_is_restored_on_opener_cards():
    assert ".win-vis { display: none !important; }" not in VIEWS, "窗景不应再被整层隐藏"
    assert ".win-vis { display: block; }" in VIEWS
    # DOM 与真实开合角度的接线本来就是现成的，不在视觉修正里重造
    assert '<div class="win-vis" data-win-mode="' in JS
    assert '<div class="win-frame"></div>' in JS
    assert '<div class="win-gap" style="opacity:' in JS
    assert '<div class="win-sash" style="' in JS
    # 窗景与读数同一排，垂直居中；读数自己收缩，不把窗景挤出卡片
    for token in (
        "display: flex !important; align-items: center !important; gap: 6px;",
        "width: 50px; height: 65px; perspective: 420px;",
        # 3.0.2 P-3：读数行按内容收拢（原 flex:1 1 auto 把「位置」推到卡缘留空腔）
        "flex: 0 1 auto; width: auto; min-width: 0; align-self: center;",
    ):
        assert token in VIEWS, "窗景/读数同排契约缺失：" + token
    # 桌面向下到手机三档尺寸；≤430 与 ≤360 各有明确档位
    for token in (
        "width: 42px; height: 54px; perspective: 380px;",
        "width: 40px; height: 52px;",
        "width: 34px; height: 44px;",
    ):
        assert token in VIEWS


def test_light_group_gap_and_square_tile_constraint():
    assert ".ha-group-body { gap: 16px; }" in VIEWS, "手机端 HA 分组间距必须是 16px"
    assert ".ha-group-body > .ha-tile { min-height: 0; }" in VIEWS, \
        "方格卡必须放弃 min-height:120px，否则三列网格里的灯卡会溢出并挤掉列间距"


def test_release_version_is_3_0_2():
    # 用户裁定：2.12.0 之后进入 3.0.0，随后按三段 0–9 序列递增到 3.0.2
    config = (ROOT / "config.yaml").read_text(encoding="utf-8")
    assert 'version: "3.0.2"' in config
    assert 'version: "3.0.1"' not in config
    assert 'version: "3.0.0"' not in config
    assert 'version: "2.12.0"' not in config


def test_mobile_chrome_is_removed_only_by_css_and_desktop_dom_survives():
    for token in (
        "html[data-theme] #homePanel .room-note { display: none !important; }",
        "html[data-theme] #homePanel .room-head > div:first-child { display: none; }",
        "html[data-theme] #homePanel .room-head .search-box { display: none; }",
    ):
        assert token in VIEWS, "手机端红色方框内容未隐藏：" + token
    # 搜索、标题、摘要、房间来源提示仍在 DOM 中（桌面版需要 / 也可继续更新计数）
    for token in ('id="roomTitle"', 'id="roomSub"', 'id="roomSearchInput"',
                  'class="room-note"', 'id="roomScope"', 'id="roomFilter"'):
        assert token in INDEX, "移动端只隐藏不该删 DOM：" + token
    # 手机隐藏只发生在 ≤640px 的媒体块里
    block = VIEWS[VIEWS.index("@media (max-width: 640px) {\n    html[data-theme] #homePanel .room-note"):]
    assert "html[data-theme] #homePanel .room-note { display: none !important; }" in block[:500]


def test_mobile_opener_cards_are_square_with_core_controls_only():
    for token in (
        "aspect-ratio: 1 / 1;",
        "justify-content: space-between;",
        "html[data-theme] #homePanel #roomDeviceGrid .device-item:not(.ha-device) .room-chip,",
        "html[data-theme] #homePanel #roomDeviceGrid .device-item:not(.ha-device) .device-sn,",
        "html[data-theme] #homePanel #roomDeviceGrid .device-item:not(.ha-device) > .device-status,",
        "html[data-theme] #homePanel #roomDeviceGrid .device-item:not(.ha-device) > .device-hint {",
        "@media (min-width: 556px) and (max-width: 640px)",
        "grid-template-columns: repeat(3, minmax(0, 1fr));",
        "> .dev-hero,",
        "> .slider-group,",
        "> .dev-controls {",
    ):
        assert token in VIEWS, "正方形开窗器卡契约缺失：" + token
    # 核心控制必须仍在 DOM/JS 中（只是卡面不显示次要文字）
    assert "class=\"position-slider\"" in JS
    assert "class=\"ctrl-btn primary\"" in JS
    assert "class=\"room-chip" in JS
    assert "class=\"device-sn\"" in JS
    assert "class=\"device-hint\"" in JS


def test_mobile_type_scale_and_compact_two_by_two_overview():
    for token in (
        "--mob-fs-caption: 10px;",
        "--mob-fs-label: 11px;",
        "--mob-fs-body: 12px;",
        "--mob-fs-title: 14px;",
        "--mob-fs-section: 16px;",
        "--mob-fs-metric: 26px;",
    ):
        assert token in VIEWS, "手机端 6 级字号阶梯缺：" + token
    for token in (
        "html[data-theme] #homePanel #statusGrid {\n        display: grid !important;\n        grid-template-columns: repeat(2, minmax(0, 1fr)) !important;",
        "min-height: 42px;",
        "html[data-theme] #homePanel #statusCard .status-top .panel-sync-tip { display: none !important; }",
        "min-height: 46px; padding: 6px 9px 6px 8px;",
        "height: 36px; min-height: 36px; padding: 0 12px; gap: 4px;",
        "color: var(--sea-ink);\n        font-size: var(--mob-fs-body); line-height: 1.2;",
    ):
        assert token in VIEWS, "手机端紧凑概览契约缺失：" + token
    # 概览核心 DOM id / 文案仍保留，2×2 只是 CSS 排布；手机隐藏更新时间不改数据
    for token in ('id="statusGrid"', 'id="statusSummary"', 'id="overviewCounts"',
                  'id="panelSyncTip"', 'id="gatewayContainer"', 'id="gwOverviewBtn"'):
        assert token in INDEX, "概览 DOM 钩子被删除：" + token
    assert len(re.findall(r'class="status-item"', INDEX)) == 4


def test_mobile_top_chrome_type_is_one_coordinated_scale():
    for token in (
        "--chrome-fs-brand: 13px;",
        "--chrome-fs-version: 9px;",
        "--chrome-fs-control: 11px;",
        "--chrome-fs-meta: 10px;",
        "--chrome-fs-count: 10px;",
        "--chrome-fs-filter: 11px;",
        "--chrome-fs-sup: 8px;",
        "--chrome-fs-brand: 12px;",
        "--chrome-fs-version: 8px;",
        "--chrome-fs-control: 10px;",
        "--chrome-fs-meta: 9px;",
        "--chrome-fs-count: 9px;",
        "--chrome-fs-filter: 10px;",
        "--chrome-fs-sup: 7px;",
    ):
        assert token in VIEWS, "顶栏字号层级缺：" + token
    for token in (
        "html[data-theme] .page > .header h1 { font-size: var(--chrome-fs-brand); line-height: 1.2; }",
        "html[data-theme] .page > .header .ver { font-size: var(--chrome-fs-version); line-height: 1.2; }",
        "html[data-theme] #gwOverviewBtn { font-size: var(--chrome-fs-control); }",
        "html[data-theme] #topTabs .top-tab { font-size: var(--chrome-fs-control); }",
        "html[data-theme] #topTabs .top-tab-beta { font-size: var(--chrome-fs-sup); }",
        "html[data-theme] #homePanel .room-label { font-size: var(--chrome-fs-meta); }",
        "html[data-theme] #homePanel .room-tab { font-size: var(--chrome-fs-control); }",
        "html[data-theme] #homePanel .room-tab .cnt { font-size: var(--chrome-fs-count); }",
        "html[data-theme] #homePanel .room-tools .seg-btn { font-size: var(--chrome-fs-filter); }",
    ):
        assert token in VIEWS, "顶栏字号映射缺：" + token
    for token in (
        "html[data-theme] .page > .header { gap: 4px; padding-top: 2px; }",
        "html[data-theme] .page > .header .brand { height: 34px; padding: 3px 9px 3px 5px; gap: 6px; }",
        "html[data-theme] .page > .header .icon-btn { width: 32px; height: 32px; }",
        "html[data-theme] #gwOverviewBtn { height: 34px; padding: 0 8px; gap: 4px; }",
        "html[data-theme] #topTabs { padding: 3px; gap: 2px; }",
        "html[data-theme] #topTabs .top-tab { height: 34px; min-height: 34px; padding: 0 2px; }",
        "html[data-theme] #homePanel .room-bar { margin: 6px 0 6px; padding-top: 6px; gap: 4px; }",
        "html[data-theme] #homePanel .room-tab {\n        height: 34px; min-height: 34px; padding: 0 10px; gap: 3px;\n    }",
        "html[data-theme] #homePanel .room-tools .seg-btn {\n        height: 28px; padding: 0 7px; border-radius: 8px;\n    }",
        "html[data-theme] .page > .header .brand { height: 32px; padding: 2px 8px 2px 4px; gap: 5px; }",
        "html[data-theme] #gwOverviewBtn { height: 32px; padding: 0 7px; gap: 3px; }",
        "html[data-theme] #topTabs .top-tab { height: 32px; min-height: 32px; }",
        "html[data-theme] #homePanel .room-bar { margin: 4px 0 4px; padding-top: 4px; }",
        "html[data-theme] #homePanel .room-tab { height: 32px; min-height: 32px; padding: 0 8px; gap: 2px; }",
        "html[data-theme] #homePanel .room-tools .seg-btn { height: 26px; padding: 0 6px; }",
    ):
        assert token in VIEWS, "顶栏紧凑尺寸契约缺失：" + token


def test_mobile_overview_button_is_content_width_and_theme_toggle_is_round():
    """实机反馈：网关概览不再拉宽填满中段；单档明暗按钮锁成与高度相等的正圆。"""
    for token in (
        "html[data-theme] .page > .header { justify-content: space-between; }",
        "html[data-theme] .page > .header #gwOverviewBtn {\n        flex: 0 0 auto; min-width: 0; width: auto;\n        padding: 0 8px; gap: 4px; justify-content: center;\n    }",
        "html[data-theme] #gwOverviewBtn .gw-overview-chev { margin-left: 2px; }",
        "html[data-theme] .page > .header .theme-switch {\n        width: 32px; min-width: 32px; height: 32px; padding: 0;\n        border: 0; background: transparent; justify-content: center;\n    }",
        "html[data-theme] .page > .header .theme-option {\n        width: 32px; height: 32px; padding: 0; border-radius: 50%;\n    }",
        "html[data-theme] .page > .header .theme-option {\n        width: 30px; height: 30px;\n    }",
    ):
        assert token in VIEWS, "顶栏按钮比例修正契约缺失：" + token
    # 旧拉伸规则仍在 starsea.css；补丁文件必须在其后加载才能覆盖它
    assert "flex: 1 1 auto; min-width: 0; justify-content: flex-start;" in STARSEA
    assert INDEX.index("css/starsea.css") < INDEX.index("css/starsea-views.css"), \
        "内容定宽补丁必须在旧 flex:1 1 auto 规则之后加载才能生效"
