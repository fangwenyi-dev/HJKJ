# -*- coding: utf-8 -*-
"""v2.10.2 手机端「掌间潮汐」回归：把真机截图里的三个根因钉死。

1) 320/360px 下两个筛选组超宽折行 → 紧凑同一行；
2) .ctrl-btn 继承桌面 aspect-ratio:1/1 + width:min(44px,100%)，在 4 键卡上
   44px 按钮塞进 ~32px 列而互相重叠 → 宽度交给网格、aspect 复位；
3) 场景卡 78vw 只露第二张一条缝 → 半宽双卡 + 暖琥珀快捷卡；
附带：大号读数/「开启位置」下移、状态点与顺序、版本号恢复、99.0%→99%。
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WWW = ROOT / "www"
INDEX = (WWW / "index.html").read_text(encoding="utf-8")
JS = (WWW / "js/huijian.js").read_text(encoding="utf-8")
TIDE = (WWW / "css/tide.css").read_text(encoding="utf-8")
TIDE_CODE = re.sub(r"/\*.*?\*/", "", TIDE, flags=re.S)


def test_ctrl_btn_returns_width_to_grid_and_resets_aspect_ratio():
    assert "aspect-ratio: auto" in TIDE_CODE, "必须复位桌面圆钮的 1/1 比例，否则两列 4 键互相重叠"
    assert "width: 100%; aspect-ratio: auto" in TIDE_CODE, "主控键宽度应交给 .dev-controls 的网格列"
    assert "justify-self: stretch" in TIDE_CODE, "主控键必须铺满列，不能再居中 44px"
    assert "aspect-ratio: 1" not in TIDE_CODE, "潮汐层不能保留 1:1 比例"
    # 桌面保持 44px 高，手机收一档到 36–38px；两者均沿用 3/4 等分网格
    assert ".ctrl-btn { height: 38px; border-radius: 12px; }" in TIDE
    assert "#homePanel .room-grid .device-item:not(.ha-device) .ctrl-btn { height: 38px; border-radius: 11px; }" in TIDE
    assert "height: 36px; border-radius: 10px;" in TIDE


def test_mobile_filters_are_compact_and_fit_one_row_at_320():
    assert "#homePanel .room-tools .seg-btn { height: 32px; padding: 0 8px; font-size: 11px; border-radius: 10px; }" in TIDE
    assert "#homePanel .room-tools .seg-filter { padding: 3px; gap: 1px; flex: 0 1 auto; }" in TIDE
    assert "padding: 0 7px; font-size: 10.5px;" in TIDE, "≤360 再降一档，保证 320px 仍同行"


def test_mobile_scene_cards_are_half_width_with_warm_quick_card():
    assert "width: calc((100% - 10px) / 2)" in TIDE_CODE, "手机场景卡按设计稿为半宽双卡"
    assert ".scene-card-quick" in TIDE_CODE
    assert "var(--tide-brass-soft)" in TIDE_CODE and "var(--tide-brass-line)" in TIDE_CODE


def test_mobile_opener_readout_and_status_follow_the_design_hierarchy():
    assert "grid-template-columns: auto auto; grid-template-rows: auto auto" in TIDE_CODE, \
        "手机读数区应把数字/单位放第一行、开启位置放第二行"
    assert '<span class="dev-position-cap">开启位置</span>' in JS
    assert "> .device-status" in TIDE_CODE and ".device-status::before" in TIDE_CODE, \
        "手机状态行需要移到读数下方并带状态点"
    # DOM 顺序不动，视觉顺序用 order（用选择器确认六个直接子项都有归属）
    for order in (1, 2, 3, 4, 5, 6):
        assert re.search(r"order:\s*%d;" % order, TIDE), "缺少移动端卡内视觉顺序 order:%d" % order
    assert "#homePanel .room-grid .device-item:not(.ha-device) .dev-position-num {\n        grid-column: 1; grid-row: 1; font-size: 40px;" in TIDE


def test_mobile_version_visible_and_compact_decimal_format():
    assert ".page > .header .ver { display: none; }" not in TIDE_CODE, \
        "手机顶栏已改成纵向品牌字标，版本不再占用横宽，应恢复显示"
    assert "const pretty = /^-?\\d+\\.0+$/.test(raw) ? String(Number(raw)) : raw;" in JS, \
        "99.0% 应按设计稿显示为 99%"
    assert "return pretty + unit;" in JS
    assert "v2.10.2" in JS and "v2.10.2" in TIDE, "本次修复带版本注释，便于回溯"
